# UX design and UX features

Status: proposed. Nothing described here is implemented. Pilot: the dashboard (`designs/dashboard/dashboard.md`).

## Summary

Two new epic kinds for work whose result a person uses through an interface:

| Kind | Counterpart | Produces | Human gate |
|---|---|---|---|
| `kind:ux-design` | `kind:design` (the initiative's design phase) | users and tasks, flows, mockups in the brand, a clickable prototype, task tests | `gate:ux-design`: the owner tries the prototype |
| `kind:ux-feature` | `kind:feature` (`designs/qa-loop/qa-loop.md`) | the built interface, matched to the approved design | `gate:build-to-deploy`: the owner tries the build |

`kind:design` keeps its meaning: phase 2 of an initiative, which produces the technical design (`<topic>-tdd.md`)
between `gate:plan-to-design` and `gate:design-to-build`. A design epic whose initiative has an interface can file
a `ux-design` epic as one of its children.

## Why UX work is different

A feature is correct when it does what its charter says. An interface also has to work for a **person**: someone
with a goal, a device, limited attention and no knowledge of the code. Four things follow, and each one changes a
stage of the loop:

1. **Success is behavioural.** "The approve button exists" is a functional test; "the owner can approve a plan
   from a Telegram link on a phone, having read the plan, in under a minute" is a UX test. Every stage is judged against
   **named users doing named tasks**, written down before anything is drawn.
2. **The judge must not know the implementation.** An agent that has read the templates finds everything. Usability
   is tested by agents that see only what a user sees: the rendered screen and its accessibility tree.
3. **Simulated users are a proxy.** Agents can find many problems cheaply, but only a person can say whether the
   interface works for them. The owner is the first real user, at both gates, and the owner's findings outrank the
   agents'.
4. **Look and feel are part of the contract.** Brand, layout, states (empty, long, error), phone and desktop widths,
   and accessibility are specified in the design and checked in every round, not left to the engineer.

## Users and tasks

The backbone of both kinds. Written in `ux-design`, frozen at its gate, and read by every later stage.

```yaml
# designs/<initiative>/<epic>/users.yaml
users:
  - id: owner
    who: Runs the campaigns; approves gates; often away from the desk.
    contexts:
      - {device: phone, width: 390, arrives_from: telegram link, attention: short}
      - {device: laptop, width: 1280, arrives_from: bookmark, attention: focused}
    knows: heliograph concepts (gate, epic, campaign); not ids or file layout
tasks:
  - id: T1
    user: owner
    context: phone
    goal: Approve or revise a plan, having read it.
    start: /i/<gate-id>            # where the user arrives
    success: gate closed with approved:/revise:; the plan was opened first
    targets: {max_actions: 4, max_seconds: 60}
    frequency: daily               # from evidence where it exists (below)
  - id: T2
    user: owner
    context: laptop
    goal: Find out what each agent is doing and which one is stuck.
    start: /
    success: names the stuck agent and its task
    targets: {max_actions: 3}
```

**Evidence.** For a redesign, real use is the evidence: the dashboard's `.heliograph/dashboard-actions.jsonl` (which
verbs, how often, from which page), the bot's `channels-state.json`, and the owner's own description. Frequencies come
from those, not from guesses. When there is no evidence, the designer asks the owner with `QUESTION:` comments before
anything is drawn.

## `kind:ux-design`

Files in the meta repo:

```
designs/<initiative>/<epic>/
  ux.yaml          goal, repo, app profile, brand, viewports, off_limits, stop, usage
  users.yaml       users and tasks (above)
  brand/           brand.json (tokens), swatches.png, the source guide's screenshot
  inventory/       current screens: screenshots per viewport, screens.yaml (redesigns only)
  fixtures/        frozen data that the prototype and the built app both render
  flows/           one flow per task: the screens and actions, as a short list and a diagram
  wireframes/      greyscale HTML, structure only
  mockups/         tokens.css, one HTML file per screen state, PNG per viewport
  prototype/       the mockups linked into a clickable whole (plain HTML, no build step)
  tests/           task tests generated for the ux-feature (below)
  rounds/NN/       evaluation results per design round
  state.json       stage, round, hashes, halt reason
```

```yaml
# ux.yaml
goal: Give the dashboard a clear Parhelion Labs interface usable on a phone and a laptop.
repo: heliograph
app:
  profile: dashboard                 # sandbox profile serving the app (image heliograph/browser)
  serve_fixture: python3 -m dashboard serve --snapshot fixtures/snapshot.json
brand:
  guide: brand/parhelion/style-guide.html   # path in the meta repo; required
  assets: [brand/parhelion/logo.svg, brand/parhelion/fonts/]
viewports: {phone: 390, desktop: 1280}
off_limits: [routes, POST endpoints and their fields, CSRF and hash checks, JSON twins]
review_wireframes: false             # true adds an owner checkpoint on wireframes (see Open questions)
stop: {design_rounds: 3}
usage: {}
```

### Stages

1. **Users and tasks.** The `ux-designer` writes `users.yaml` from the goal, the evidence and the owner's answers.
2. **Brand.** The handler renders `brand.guide` in a browser sandbox (network off) and extracts what it can
   deterministically: CSS custom properties, the counted computed colours, font families, sizes, weights and line
   heights of every element, `@font-face` sources, and a full screenshot. The designer names the tokens in
   `brand.json`; each token cites the extracted value or variable it comes from, so nothing is invented. A missing or
   unreadable guide parks the epic with a question; the design never starts from a guessed brand.
3. **Inventory** (redesigns). The current app is served on the fixture and every reachable screen screenshotted at each
   viewport. `screens.yaml` lists each screen's purpose, data, actions and the tasks that pass through it.
4. **Fixture.** One frozen, anonymised data snapshot with the awkward cases in it: long titles, 40 items, nothing at
   all, a crashed agent, an error. Prototype, mockups and the built app all render it, which is what makes
   screenshots comparable. The app needs a way to serve it (for the dashboard, `serve --snapshot FILE`).
5. **Flows and wireframes.** One flow per task, then greyscale wireframes of every screen state in it.
6. **Mockups.** `tokens.css` from `brand.json` (custom properties only), one static HTML file per screen state, using
   only tokens and fixture data, at every viewport. No JavaScript framework.
7. **Prototype.** The mockups linked so each task can be performed by clicking: links and buttons go to the screen
   that follows. Forms post nowhere; the next state is a separate page.
8. **Evaluate** (each design round, on the wireframes first, then the prototype):
   - **Simulated usability:** each task is attempted by `usability` agents (below) on the prototype, three runs per
     task.
   - **Heuristic review:** a `qa` agent in UX mode scores each screen against the rubric below.
   - **Style and accessibility checks** (below) on every mockup.

   The designer revises. A round ends with no failed task, no `fail` on the rubric and no failed check, or after
   `design_rounds`. Anything left goes to the gate as open notes.
9. **`gate:ux-design`.** See [Human gates](#human-gates). `approved:` freezes the design (hashes of `ux.yaml`,
   `users.yaml`, `brand/`, `fixtures/`, `mockups/`, `prototype/` and `tests/` go to `state.json`) and the handler files
   the `ux-feature` epic (or releases one that was filed blocked on it). `revise: <text>` runs one more design round.

| Rubric criterion | Question |
|---|---|
| Task fit | Does each task's flow take the fewest steps that still let the user check before acting? |
| Hierarchy | Is what needs the user most prominent? Do title, description and id read in that order? |
| Language | Are labels in the user's words, not the system's? |
| Feedback | After every action, does the user see what happened and what comes next? |
| Error and empty states | Are they designed, with a way forward? |
| Consistency | Same component, same look and behaviour, across screens. |
| Brand | Does it look like the guide: colours, type, spacing, tone? |
| Context | Usable at each viewport and attention level in `users.yaml`: phone targets ≥ 44 px, no sideways scroll. |

Each criterion is `ok`, `weak` or `fail`, with a one-line reason and the screenshot it refers to.

## `kind:ux-feature`

The feature loop with UX QA. Labelled `ux-design:<epic>` and blocked on that epic when it follows an approved design.

- **With an approved `ux-design`:** the handler generates the charter from it (below) and starts the rounds. There is
  no `gate:charter`: the owner approved the same contract at `gate:ux-design`.
- **Standalone** (a small change to an existing interface): the researcher drafts a charter with a short
  `users.yaml` and the affected screens, and `gate:charter` approves it as for any feature.

Generated charter:

- **Acceptance:** the repo's existing tests (behaviour must not change), one **task test** per task, the style and
  accessibility checks per screen state.
- **Coverage:** one row per task and per screen state.
- **Metrics:** per task: success rate of simulated users, median actions; per screen and viewport: `visual_delta`.
- **Design given to the engineer:** `users.yaml`, `flows/`, `mockups/` (HTML and PNG), `tokens.css`, `brand.json`.
  The engineer builds from the mockups; it does not improvise the look.

### UX QA (each round)

Replaces nothing in the feature loop's QA round; these steps are added, in this order:

1. **Task tests** (handler, deterministic). Each task as a Playwright script on the fixture at its context's viewport:
   completes or not, number of actions, page loads, console errors. Exceeding a target in `users.yaml` is a `major`
   finding.
2. **Style and accessibility checks** (handler, deterministic) on every screen state at every viewport:

   | Check | Rule | Severity |
   |---|---|---|
   | Errors | no console errors, page errors or failed requests | blocker |
   | Accessibility | no `serious` or `critical` axe-core violation (vendored `axe.min.js`, WCAG 2.2 AA rules) | major |
   | Keyboard | every task can be completed with the keyboard alone; focus always visible | major |
   | Contrast | text ≥ 4.5:1, large text (≥ 24 px, or ≥ 18.66 px bold) ≥ 3:1 | major |
   | Overflow | no horizontal scroll at any viewport | major |
   | Palette | every computed colour within ΔE2000 ≤ 3 of a token | major |
   | Type | every font family a brand family; every size on the type scale ±0.5 px | major |
   | Fonts local | every `@font-face` loads; no request leaves the sandbox | major |
   | Targets | interactive elements ≥ 44 × 44 px at phone width | minor |

3. **Visual conformance.** Each built screen state is screenshotted and compared with its mockup: `visual_delta` is the
   share of 8 × 8 px tiles whose mean colour differs by more than ΔE 10. With the same fixture in both, this is
   meaningful, but it is a signal, not a pass mark. A `qa` agent in UX mode sees each pair side by side with the delta
   heat map and reports layout, hierarchy, component or action differences as `major`, and spacing or alignment slips
   as `minor`.
4. **Simulated usability.** For each task, three `usability` runs on the built app (below). A task failed in two or
   more of three runs is a `major` finding; one failure, or a run over the targets, is `minor`. Each finding carries
   the run's screenshots and the agent's notes on where it hesitated.
5. **Exploration** on the real-data profile, as the feature loop does today.

Fix rounds, the minor-round allowance, deferral and stop rules are the feature loop's.

### When the design is wrong

Building can show that a mockup does not survive: a label longer than drawn, a state nobody designed, a flow that the
data does not allow. The engineer does not improvise. It comments `UX: <screen or task> <what breaks>`; the
`ux-designer` amends the design, and the handler classifies the amendment:

- **Small:** spacing, wrapping, a missing state drawn in the approved style; no new token, component or step in a
  flow. Recorded as a choice in the round report and listed at the merge gate.
- **Anything else:** the epic parks and `gate:ux-design` is refiled for just that change.

## Simulated users

A `usability` run gives one agent a persona (from `users.yaml`), one task, the start URL and the viewport, and nothing
about the implementation. It works only through a driver:

```
python3 -m campaign.ux act --session S look                 # screenshot + accessibility tree
python3 -m campaign.ux act --session S click "<accessible name>"
python3 -m campaign.ux act --session S type "<field name>" "<text>"
python3 -m campaign.ux act --session S back | goto <path-from-a-link-it-saw>
python3 -m campaign.ux act --session S done "<what I achieved>" | give-up "<why>"
```

The driver runs in the sandbox, counts actions, refuses addresses the agent has not seen on screen, and stores
every screenshot. The `usability` role's allowed tools are only that command and `Read` on its own session directory
(per-dispatch tool patterns, see [What needs building](#what-needs-building)), so it cannot read the source. After each
step the agent writes one line: what it expected and what it saw. Those lines are the "think aloud" of a usability
test and go into the finding.

The handler decides success from the app's state (was the gate closed, was the plan opened), not from the agent's
`done` claim.

**Calibration.** Simulated users are a proxy. At each human gate the owner performs the same tasks (below); the
handler records, per task, whether the owner and the simulated users agreed (both succeeded, both struggled, or not).
The agreement rate is reported at every gate. While it is below 0.8 over the last 10 tasks, simulated-usability
findings are capped at `minor` and the owner's walkthrough is required, not optional, at both gates.

## Human gates

The owner is the first real user, so each gate is a short usability session, not only a document review.

- **What the gate shows:** the tasks as a checklist, a link to the running prototype or build on the fixture
  (`sandbox up <epic>`, published on 127.0.0.1 and reachable over Tailscale), the mockups and before screenshots side by
  side, the brand swatches, the simulated-usability results per task, check results, open notes and (at the merge gate)
  recorded amendments, `visual_delta` per screen and before/after screenshots.
- **Owner walkthrough:** the owner does the tasks on the phone and the laptop, as they would. The gate page (in the
  dashboard, and the bot's `View`) has a box per task: `easy`, `slow` or `failed`, with an optional note and
  screenshot. Each `slow` or `failed` becomes an **owner finding**.
- **Owner findings outrank agent findings.** They are `major`, cannot be deferred, and only the owner can close one:
  at the next gate it is listed as "you reported this; it is fixed, please confirm".
- `approved:` passes the gate as before; `revise: <text>` also turns the text into owner findings.

## Roles

| Role | New? | Writes | Notes |
|---|---|---|---|
| `ux-designer` | new | `designs/<initiative>/<epic>/` only | users and tasks, brand tokens, flows, wireframes, mockups, prototype, amendments |
| `usability` | new | its session directory | simulated user; sees only the screen; tools limited to the driver |
| `qa` (UX mode) | mode of the existing role | round reports | heuristic review, visual conformance, exploration |
| engineer, integrator | existing | product repo | build from the mockups; integrator merges into `feature/<epic>` without a PR |

The designer, the reviewer and the simulated users are separate dispatches with separate contexts, so the design is
never grading itself.

## What needs building

| # | Piece | Where |
|---|---|---|
| 1 | `hg_browser.audit(page)` (style checks), `hg_browser.shots(routes, viewports)`; Pillow and a vendored `axe.min.js` in the browser image | `lib/sandbox/images/browser/` |
| 2 | Brand extraction: `python3 -m campaign.ux brand <guide> --out DIR` | `lib/campaign/ux.py` (new) |
| 3 | The `campaign.ux act` driver and the `usability` role; per-dispatch tool patterns (`Read(<session>/**)`, `Bash(python3 -m campaign.ux act:*)`) in `dispatch.sh` | `lib/campaign/ux.py`, `roles/usability.yaml`, `skills/dispatch/dispatch.sh` |
| 4 | `ux-design` handler: stages, design rounds, evaluation, hashes, `gate:ux-design`; `ux-designer` role | `lib/campaign/handlers/ux_design.py`, `roles/ux-designer.yaml` |
| 5 | `ux-feature` handler: charter generation, UX QA steps in the round, `UX:` amendments | `lib/campaign/handlers/ux_feature.py`, `lib/campaign/qa.py` |
| 6 | Gate walkthrough: per-task verdicts, owner findings, agreement tracking; images in `View` (`sendMediaGroup`) and on dashboard cards | `lib/ops/`, `lib/channels/view.py`, `lib/dashboard/` |
| 7 | Register both kinds (`handlers/__init__.py`, `campaign.config` `kinds` and `default_hours`); let a design epic file `ux-design` children | `lib/campaign/` |
| 8 | Dashboard pilot prerequisites: `serve --snapshot FILE`, a fixture, an Agents list route | `lib/dashboard/` |

Order: 1 and 2 (each testable alone), then 3, then 4 and 7, then 5, then 6. 8 goes with the pilot.

Done when:

- 1: `audit` reports a seeded off-palette colour, a 3:1 body text, a 500 px element at 390 px, an unlabeled button
  (axe), and nothing on a page that follows its tokens.
- 2: on a sample guide, every token in `brand.json` traces to an extracted value.
- 3: a `usability` agent completes a two-step task on a fixture app, cannot open a file outside its session, and its
  success is decided from app state.
- 4: a `ux-design` epic on a two-page fixture app reaches `gate:ux-design` with users, tasks, mockups, prototype and
  simulated-usability results; `revise:` runs one more round.
- 5: a seeded mismatch (wrong colour, a task needing an extra click) is found in round 1 and fixed by round 2.
- 6: an owner `failed` verdict becomes a major finding that only the owner can close.

## Pilot: the dashboard

1. A `ux-design` epic, `repo:heliograph`. Users: the owner, on phone (from Telegram links) and laptop. Starting tasks,
   to be checked against `dashboard-actions.jsonl` and the owner:
   - T1: approve or revise a plan after reading it, from a Telegram link, on the phone;
   - T2: see what each agent is doing and which is stuck;
   - T3: find why a campaign stopped and retry or drop the item;
   - T4: find the open epics of an initiative, in a campaign or not;
   - T5: check usage before starting a campaign.

   Screens: Todo, Agents (a list, new), agent page, Campaigns, campaign page, Epics, issue page, Search, login.
2. A `ux-feature` epic blocked on it. Today all styling is one inline `CSS` string in `lib/dashboard/app.py`; the build
   moves it to `static/` with `tokens.css` and the vendored fonts.

The brand guide is the Parhelion Labs style guide; its path in the meta repo goes in `brand.guide`. Fonts must be
copied into `lib/dashboard/static/fonts/` under a licence that allows it.

## Budget

One `usage` budget per epic. Design rounds are bounded by `design_rounds` (default 3), build rounds by `max_rounds`
(default 10). The cost is in agents reading images. For the pilot, about 9 screens × 2 states × 2 viewports = 36 images
per review, plus 5 tasks × 3 runs × about 6 actions = about 90 screenshots per round of simulated usability.

## Open questions

1. **Where is the style guide?** It is not in the GitHub repos; it is assumed to be in the Parhelion meta repo.
2. **Wireframe checkpoint.** `review_wireframes: true` would add a third owner gate after the wireframes, before
   any visual work. Worth it for a new product; probably not for this redesign.
3. **Runs per task.** Three simulated runs per task is a starting guess; the agreement rate should show whether more
   are needed.
4. **Reviewer role.** The `qa` role in a UX mode, or a separate `ux-reviewer` role that carries the rubric as
   directives without touching QA?
5. **Dark mode.** Only if the guide has one.
