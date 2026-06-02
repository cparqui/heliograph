---
name: plan
description: 'Initiative planning. Two modes — Phase 1 (planning → design): draft the executive summary collaboratively, propose the design epic + needed births, and file `gate:plan-to-design`. Phase 2 (design → build): once the TDD is signed, propose build epic(s) + births, and file `gate:design-to-build`. Trigger phrases: "/plan", "/plan <initiative-slug>", "plan the <slug> initiative", "let''s start planning <thing>", "draft the build epics", "ready to roadmap the build".'
---

# Plan — initiative planning + epic creation

This skill is the PM's primary planning instrument. It bridges the two epic-as-interface transitions where the workflow's deliverable + forward-plan get bundled and handed to the user for approval. /plan does **not** start work; it produces the **artifacts and the gate** that authorize work to begin.

**Authoritative specs:**
- `designs/heliograph-v1/epic-as-interface.md` — phases, gates, written-word surfaces.
- `designs/heliograph-v1/gate-tasks.md` — gate structure, lifecycle, br encoding.
- `designs/heliograph-v1/br-vocabulary.md` — types, statuses, labels, comment prefixes.

## Two modes

| Mode | When | Inputs | Outputs |
|---|---|---|---|
| **plan** (Phase 1 → 2) | An initiative has accumulated enough planning notes; PM judges "ready to commit." | `notes/<slug>/`, conversation with user | `designs/<slug>/<topic>.md` (exec summary), design epic, `gate:plan-to-design` |
| **roadmap** (Phase 2 → 3) | Design epic's TDD is solid; PM ready to slice build work. | `designs/<slug>/<topic>-tdd.md`, signed-off exec summary | One or more build epics, `gate:design-to-build` |

Mode is auto-detected when an initiative slug is supplied:
- No `designs/<slug>/<topic>.md` on disk → **plan** mode.
- Exec summary exists AND a design epic exists AND a `<topic>-tdd.md` is present → **roadmap** mode.
- Anything else → ask the user.

`--mode plan|roadmap` overrides detection.

## Arguments

| Flag | Required | Default | Description |
|---|---|---|---|
| `<initiative-slug>` | no | — | Initiative slug (kebab-case, descriptive, stable — e.g. `alltold-onboarding`). If omitted, PM asks. |
| `--mode plan\|roadmap` | no | auto-detect | Force a mode. |
| `--topic <name>` | no | `<slug>` | Override the `<topic>` in `designs/<slug>/<topic>.md`. Rarely used — only for multi-topic initiatives. |
| `--dry-run` | no | false | Print proposed artifacts; no br writes, no file commits. |

`/plan` is a slash command; the PM invokes the skill from its own session. Workers are not dispatched by this skill — the PM does the planning conversation directly.

## When to invoke

- A new initiative has emerged from chat and notes; PM wants to commit it as a planned initiative (**plan** mode).
- A design epic's TDD has been signed off via mid-epic gate(s) or PM judgment; PM wants to roadmap the build (**roadmap** mode).
- The user explicitly says "/plan", "let's plan X", or "ready to file build epics for X."

## When NOT to invoke

- The user is still exploring — no concrete intent yet. Keep talking + accumulating `notes/<slug>/YYYY-MM-DD-<topic>.md` entries until distillation is warranted.
- You're filing a single mid-epic gate (e.g. `gate:test-strategy`) — that's a one-off `br create --type gate`, not a /plan ceremony.
- You're authoring a build/deploy follow-up gate (`gate:build-to-deploy`) — that's the integrator's responsibility after the PR opens, not /plan.

## What this ceremony produces

### plan mode
- `designs/<slug>/<topic>.md` — the executive summary, PM-authored from notes + chat.
- `notes/<slug>/_README.md` if absent — pointer to the exec summary.
- A design epic in br (`pl-design-<slug>-<hash>`, `type=epic`, `phase:design`, `initiative:<slug>`).
- A gate task in br (`pl-gate-plan-to-design-<hash>`, `type=gate`, `gate:plan-to-design`, `assignee=tai`).
- Commit recording the exec summary + any `_README.md`.
- Births needed (architect, product if used) are *named* in the gate's `design` field — actual /birth happens after gate approval.

### roadmap mode
- One or more build epics in br (`pl-build-<slug>-<hash>`, `phase:build`, `initiative:<slug>`).
- A gate task in br (`pl-gate-design-to-build-<hash>`, `type=gate`, `gate:design-to-build`, parented to the design epic).
- Births needed (engineer, integrator, devops) named in the gate's `design` field.
- No new files on disk — build epics generally don't author their own design doc (they reference the exec summary + TDD via `epic.design`).

### What it does NOT produce
- Leaf tasks under the new epics — those are filed lazily once builds are ready to dispatch (PM judgment, often via `br create` directly during /supervise).
- The births themselves — /birth is a separate ceremony, invoked AFTER the gate closes.
- Any push or PR — code never leaves the meta-repo at planning time.
- A dispatch — /plan ends with a gate, never with a worker subprocess.

## Procedure — plan mode

### 1. Establish initiative slug

If the user didn't pass one, AskUserQuestion:
- Propose a kebab-case slug derived from the conversation topic (e.g. "alltold onboarding flow" → `alltold-onboarding`).
- Offer 2–3 alternates; let the user pick or override.

Slugs MUST be lowercase ASCII alphanumeric + single hyphens, ≤48 chars (br's `--slug` normalizer cap). Stable for the initiative's life.

### 2. Read existing context

- If `notes/<slug>/` exists: list the files; offer to read them. The user typically wants the PM to come in informed.
- If `designs/<slug>/<topic>.md` already exists: ABORT plan mode and switch to roadmap mode (or warn + confirm — the user may want to re-author).
- Re-read the `pm` role yaml + `br-vocabulary.md` if context is thin (you're presumably already loaded with these via session-start).

### 3. Scope conversation

Free-form chat with the user, oriented around:
- **What we're building (one paragraph).**
- **Why this initiative — what problem it unblocks / what value it creates.**
- **Out of scope** — be explicit. Initiatives drift without a written negative list.
- **Locked-in decisions** — anything the user has already settled. Name them D1, D2… for later reference.
- **Phases + epics expected** — sketch the design/build/deploy shape (PM's first cut; refined into the design epic proposal).

Use `AskUserQuestion` sparingly — this is a conversation, not a form. Save the question tool for the final approval prompt.

### 4. Draft the exec summary

Compose `designs/<slug>/<topic>.md` per the template below. PM writes the first draft; user reviews/edits inline. Iterate until the user signals "good."

#### Exec summary template

```markdown
# <slug> — exec summary

**Initiative slug:** `<slug>`
**Phase 1 status:** [in-progress | spike PASS / FAIL | refined]
**Authored by:** <pm-identity> (PM)
**Date:** <ISO date>

---

## One paragraph

[The whole initiative compressed into 3–5 sentences. What we're building, the headline mechanism, why now.]

## Why this initiative

[1–2 paragraphs: the user-side or business-side motivation. What's blocked
today that this unblocks. What signal we expect to validate.]

## What we're building (high-level)

- **Component / change 1** — one-line summary.
- **Component / change 2** — one-line summary.
  (Etc. Keep the surface map small; the TDD does the depth.)

Untouched: [list components/areas explicitly left alone]
Unused during this initiative: [if applicable]

## Locked-in decisions

- **D1.** [short title.] [one-line rationale, link to evidence if any.]
- **D2.** [...]
  (Number them so future docs can reference "per D3" without re-quoting.)

## Out of scope (this initiative)

- [Explicit negative list.]
- [Things you'd worry might creep in if not named here.]

## Phases and epics expected

| Phase | Status | Epic | Notes |
|---|---|---|---|
| 1 Planning | [status] | (pre-epic) | [notes] |
| 2 Design | next | `pl-design-<slug>-<hash>` | [expected TDD shape] |
| 3 Build | future | `pl-build-<slug>-<hash>` | [expected slice(s)] |
| 4 Deploy | future | `pl-deploy-<slug>-<hash>` | [expected rollout] |

## References

- Notes: `notes/<slug>/...`
- (Spike br IDs, related initiatives, etc.)
```

The exec summary is the **singular durable contract** for the initiative (per epic-as-interface.md §Three classes). Don't rush it.

### 5. Compose the design-epic proposal

Build the design epic's br fields:

- **Title:** `Design <slug> — <one-line goal>` (imperative; what the design phase delivers).
- **Type:** `epic`.
- **Priority:** P1 by default (initiatives are not low-priority by default).
- **Labels:** `initiative:<slug>`, `phase:design`, plus any topic labels (`heliograph`, `tech-debt`, etc.).
- **Description:** 1 paragraph — what this epic delivers (the TDD, optionally PDD), and the architect/product assignments expected.
- **Design field:** describes what doc(s) this epic will *produce*. Link to the exec summary; list expected TDD section outline.
- **Parent:** none (epic is top-level).
- **Slug for ID generation:** `--slug=design-<initiative-slug>` → produces `pl-design-<slug>-<hash>`.

### 6. Compose the gate proposal

Build the `gate:plan-to-design` task per gate-tasks.md §br encoding:

- **Title:** `Gate: plan-to-design — <slug>`.
- **Type:** `gate`.
- **Priority:** P1.
- **Labels:** `gate:plan-to-design`, `initiative:<slug>`.
- **Assignee:** the user (e.g. `tai`).
- **Parent:** none (gate 1 is top-level — the design epic doesn't exist yet at file time; we file the epic AS PART OF approval, see step 8).
- **Description:** what's being approved + how to approve. Use the gate-tasks.md §Description template.
- **Design field:** bundles the artifacts under review + the forward plan + births needed. Use the gate-tasks.md §Design field template.
- **Slug for ID:** `--slug=gate-plan-to-design-<slug>` → produces `pl-gate-plan-to-design-<slug>-<hash>` (or shorter slug if the normalized cap forces it).

### 7. Single one-shot approval — AskUserQuestion

Present the full proposal in one prompt with these options:

- **Approve as drafted** *(recommended)* — file the exec summary + design epic + gate.
- **Edit exec summary** — user provides changes; loop back to step 4.
- **Edit epic / gate proposal** — user adjusts titles, scope, births list; loop back to step 5–6.
- **Cancel** — abort, no writes.

Show the proposal as a single readable block (exec summary path + filename, epic title/labels/description, gate title/labels/design). User can scan it in one read.

### 8. On approve, execute in order

a. Write `designs/<slug>/<topic>.md` with the approved content. (Create the directory if absent.)

b. If `notes/<slug>/` exists but has no `_README.md`: write one:
   ```markdown
   # notes/<slug>/ — planning notes

   These notes predate the executive summary. See
   [`designs/<slug>/<topic>.md`](../../designs/<slug>/<topic>.md) for current
   authoritative content. Notes here are append-only history.
   ```
   If `notes/<slug>/` doesn't exist at all, skip — no notes to point at.

c. Create the design epic:
   ```bash
   br create "Design <slug> — <goal>" \
     --type epic \
     --priority 1 \
     --slug design-<slug> \
     --labels initiative:<slug>,phase:design \
     --assignee <pm-identity> \
     --actor <pm-identity> \
     --description "<one-paragraph description>"
   br update <epic-id> --design "<design-field content>" --actor <pm-identity>
   ```
   (`--design` is not a `br create` flag — set via `br update` immediately after creation.)

d. Create the gate:
   ```bash
   br create "Gate: plan-to-design — <slug>" \
     --type gate \
     --priority 1 \
     --slug gate-plan-to-design-<slug> \
     --labels gate:plan-to-design,initiative:<slug> \
     --assignee tai \
     --actor <pm-identity> \
     --description "<description per template>"
   br update <gate-id> --design "<design-field bundling artifacts + forward plan + births>" --actor <pm-identity>
   ```

e. Add an audit comment on the gate referencing the design epic ID (so the closure loop has a clean back-pointer):
   ```bash
   br comments add <gate-id> --actor <pm-identity> \
     --message "Bundle: exec summary at designs/<slug>/<topic>.md + design epic <epic-id>. On approval: design epic activates; PM dispatches architect (births as needed)."
   ```

f. Commit the meta-repo edits (PM allowed per CLAUDE.md):
   ```bash
   git add designs/<slug>/ notes/<slug>/_README.md  # second path only if written
   git commit -m "plan: file <slug> initiative (exec summary + design epic + gate:plan-to-design)"
   ```

### 9. Report

Show the user:
- Path to the exec summary on disk.
- Design epic ID + title.
- Gate ID + title + `br show <gate-id>` command for review.
- Next step: user reviews + closes the gate with `--reason "approved: ..."` (or `"revise: ..."`).
- Reminder that births (architect / product) happen AFTER gate approval, not now.

## Procedure — roadmap mode

### 1. Establish initiative slug + verify state

- Slug from arg or AskUserQuestion (same as plan mode step 1).
- Verify `designs/<slug>/<topic>.md` exists. If missing: refuse with a clear error pointing to plan mode.
- Verify a TDD exists at `designs/<slug>/<topic>-tdd.md`. If missing: warn that the design phase isn't done; ask whether to proceed (the PM may want to file build epics anyway if the design is informally settled). Document in the gate that the TDD path is non-canonical.
- Find the design epic: `br list --label initiative:<slug> --type epic` and pick the one labelled `phase:design`.

### 2. Re-read the artifacts

- Exec summary (refreshes scope/decisions).
- TDD (sources the build slices).
- Any closed mid-epic gates (`gate:tdd-draft-review`, etc.) — their closing comments often shape the build plan.
- Open design-epic comments — surface anything still in dispute.

### 3. Slice into build epics

PM authors a draft slice plan. Heuristics:

- **One build epic per coherent deployable change.** If the TDD has 3 independently shippable pieces, that's 3 build epics. If it's one tightly-coupled feature, that's 1 build epic with multiple leaf tasks.
- **Each build epic needs:** title (imperative, deliverable-focused), `phase:build` label, `initiative:<slug>` label, design field (links to exec summary + relevant TDD sections + acceptance criteria for the slice).
- **Repo scope:** if the slice touches a single inner repo, add `repo:<name>` label to the epic. Multi-repo slices stay unlabeled at the epic level; leaf tasks carry `repo:<name>`.
- **Sequencing:** name explicit dependencies between build epics. br supports `--deps blocks:<id>` / `--deps blocked_by:<id>` on create.

### 4. Identify births needed

Per build epic, list the identity-and-role needs:
- Engineer(s) — the worker(s) who will implement.
- Integrator — required if any leaf task is dispatched (engineer→integrator hand-off via `ready_for_merge`).
- Devops — required if Phase 4 deploy is anticipated this initiative.

If existing identities already hold the needed roles AND have memory affinity for the area, prefer reuse over new births. List the chosen identities in the gate's `design` field. (Use the project's `heliograph-identities` auto-memory note + Hindsight bank context.)

### 5. Compose the gate proposal

Build the `gate:design-to-build` task per gate-tasks.md:

- **Title:** `Gate: design-to-build — <slug>`.
- **Type:** `gate`. **Priority:** P1.
- **Labels:** `gate:design-to-build`, `initiative:<slug>`.
- **Assignee:** `tai`.
- **Parent:** the design epic ID (gate 2 is parented to the design epic per gate-tasks.md §Parent relationship).
- **Description:** what's being approved (TDD + build plan) + how to approve.
- **Design field:** bundle artifacts (TDD path, exec summary path, any PDD) + forward plan (proposed build epics with titles + slug-IDs-to-be + births needed).
- **Slug for ID:** `--slug=gate-design-to-build-<slug>`.

### 6. Single one-shot approval — AskUserQuestion

Same shape as plan mode step 7:
- **Approve** — file the build epics + gate.
- **Edit slicing** — user adjusts epics/scope; loop back to step 3.
- **Edit births** — user adjusts identity assignments; loop back to step 4.
- **Cancel** — no writes.

### 7. On approve, execute in order

a. For each build epic in the plan:
   ```bash
   br create "<title>" \
     --type epic \
     --priority 1 \
     --slug build-<slug>-<sub-slug>  # sub-slug only if multiple build epics
     --labels initiative:<slug>,phase:build[,repo:<name>] \
     --assignee <pm-identity> \
     --actor <pm-identity> \
     --description "<one-paragraph>" \
     [--deps blocked_by:<prev-build-epic-id>]   # if sequenced
   br update <epic-id> --design "<design-field>" --actor <pm-identity>
   ```

b. Create the gate (parented to design epic):
   ```bash
   br create "Gate: design-to-build — <slug>" \
     --type gate \
     --priority 1 \
     --slug gate-design-to-build-<slug> \
     --labels gate:design-to-build,initiative:<slug> \
     --assignee tai \
     --actor <pm-identity> \
     --parent <design-epic-id> \
     --description "<description>"
   br update <gate-id> --design "<bundle: TDD + build epic IDs + births>" --actor <pm-identity>
   ```

c. Audit comment on the gate referencing every filed build epic:
   ```bash
   br comments add <gate-id> --actor <pm-identity> \
     --message "Bundle: TDD at designs/<slug>/<topic>-tdd.md + build epics [<id>, <id>, ...]. On approval: design epic closes; build epics activate. Births needed: <list>."
   ```

d. Commit if any meta-repo files changed (rare — usually no file edits in roadmap mode; only br state). Skip the commit if `git status` is clean.

### 8. Report

Show the user:
- Each build epic ID + title.
- Gate ID + title + `br show <gate-id>` command for review.
- Next step: user closes gate (approved / revise); on approval, PM closes the design epic and dispatches the first engineer task (after birth ceremonies if needed).

## Safety rules

- **Never file the design epic OR build epics without the gate.** The pairing convention is structural — sign-off authorizes the next phase. Filing the epic alone leaves the workflow without an approval artifact.
- **Never file the gate alone in plan mode.** Plan mode files exec summary + design epic + gate atomically. Roadmap mode files build epics + gate atomically.
- **Never overwrite an existing exec summary** without explicit user approval (use a fresh `gate:exec-summary-update` for material post-sign-off changes — see epic-as-interface.md §Versioning).
- **Always pass through user approval** via AskUserQuestion before any br writes. /plan is a deliberate ceremony, not silent provisioning.
- **No births in /plan.** Even if the gate's design field names "swift-otter as architect," the actual /birth happens AFTER gate approval. Naming ≠ creating.
- **No leaf tasks in /plan.** Build epics get leaf tasks lazily during /supervise or directly via `br create` once the work is ready to dispatch.
- **Verify slug uniqueness** before writes: `br list --label initiative:<slug>` should return zero results in plan mode (initiative is new). If it returns results, the slug is already in use — ask the user whether to reuse or pick a different slug.
- **`--actor` is always the PM identity name** (e.g. `felix-raven`), never the role name. See br-vocabulary.md §Identity vs role.

## Combo pattern with /birth

Births named in the gate's `design` field are commitments, not executions:

```
gate:plan-to-design approved
  ↓
PM runs /birth <name> for each needed identity
  ↓
PM runs /onboard <name> <role> for each
  ↓
PM dispatches the design epic's first leaf tasks (architect work)
```

The gate is the contract; /birth + /onboard + /dispatch are the execution.

## Edge cases

### No notes folder

If `notes/<slug>/` doesn't exist, plan mode still works — the exec summary is drafted from chat alone. PM may suggest "we should drop a `notes/<slug>/YYYY-MM-DD-planning.md` summarizing this conversation for future reference," but it's not required.

### Existing partial state (recovery)

If the exec summary exists but the design epic / gate were never filed (or were closed-as-revise and need refiling):
- Plan mode re-reads the existing exec summary instead of drafting from scratch.
- AskUserQuestion offers: "use existing exec summary as-is" vs "revise."
- Proceeds to step 5+ normally.

### Initiative spans multiple repos

The exec summary stays meta-repo (`designs/<slug>/`). Build epics may carry `repo:<name>` labels per slice. Leaf tasks carry the repo label and live on inner-repo branches. No special handling at /plan time — it's just a slicing decision.

### Multi-topic initiatives

Rare. If an initiative needs `designs/<slug>/<topicA>.md` AND `designs/<slug>/<topicB>.md`, use `--topic <name>` in plan mode and run plan mode separately for each topic. Each gets its own design epic if independently scoped, or one design epic if the topics share scope. PM judgment.

## Out of scope (deferred to later skills / iterations)

- **Filing `gate:build-to-deploy`** — that's the integrator's responsibility after the PR opens, not /plan. (Integrator workflow lives in a future `/integrate` or in /supervise.)
- **Filing document-update gates** (`gate:exec-summary-update`, `gate:tdd-update`) — these are one-off `br create --type gate` invocations, not /plan ceremonies. Document in PM judgment notes.
- **Auto-detecting which existing identities to propose** — currently PM judgment; future iteration may query Hindsight bank affinity scores.
- **Templated leaf-task seeding** — /plan only files epics + gate. Leaf tasks are filed during /supervise or ad-hoc as build work becomes ready.
- **Closing the design epic on gate approval** — the user closes the gate; PM closes the design epic as a follow-up step (likely via /close). /plan doesn't watch for closure.

## See also

- **/birth** — create the identities named in a gate's `design` field, AFTER gate approval.
- **/onboard** — grant a role to an identity (second-step after /birth, before /dispatch).
- **/dispatch** — put a worker on a leaf task. Only used once epics are open and tasks are seeded.
- **/supervise** — read-only dashboard; surfaces open gates + in-flight work.
- **/close** — closes an epic after its work is done.
- **Design docs:** `designs/heliograph-v1/epic-as-interface.md`, `gate-tasks.md`, `br-vocabulary.md`.
- **PM role yaml:** `.claude/roles/pm.yaml`.
