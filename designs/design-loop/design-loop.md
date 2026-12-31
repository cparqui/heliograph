# Design loop

Status: proposed. Nothing described here is implemented. Pilot: the dashboard (`designs/dashboard/dashboard.md`).

## Summary

Heliograph has loops for experiments and for features, but nothing for how a user interface looks. `kind:design` epics
exist and are parked by `handlers/design.py` ("design workflow not implemented"). This design gives that handler a
loop: read a brand, design the screens of an app, get the owner's approval, then build, screenshot, compare and fix
until the running app matches the approved design.

It reuses the feature loop (`designs/qa-loop/qa-loop.md`) for everything after approval. The new parts are a
**design stage** before the build, a **visual review** step in each QA round, and deterministic **style checks**
that the handler runs.

Two human gates, nothing in between:

| Gate | When | What the owner approves |
|---|---|---|
| `gate:design` | before any building | brand tokens, screen list, mockups at each viewport, generated checks, budget |
| `gate:build-to-deploy` | after the build matches the mockups | merging the design branch into `main`, with before/after screenshots |

```
brand ──> inventory ──> ┌─> mockups ─> critique ─┐ ──[gate:design]──> ┌─> build ─> integrate ─> QA + visual review ─┐ ──[gate]──> main
                        └────── revisions <──────┘                   └──────────────── findings <──────────────────┘
```

## Terms

- **Brand**: the source style guide (an HTML page, plus optional logo and font files) and the **tokens** taken from it.
- **Tokens**: `brand.json`: colours, font families, type scale, spacing scale, radii, shadows, breakpoints.
- **Screen**: one route of the app in one state (for example `/todo` with items, `/todo` empty).
- **Viewport**: a width the design must hold at; default `phone` 390 px and `desktop` 1280 px.
- **Fixture**: a frozen data snapshot that both the mockups and the built app render, so their screenshots compare.
- **Mockup**: a static HTML page per screen, using only tokens and fixture data.
- **Design round**: mockups → critique → revision, before the gate.
- **Visual review**: in a QA round, compare each built screen with its approved mockup.

## Epic and files

An epic labelled `kind:design` with `repo:<repo>` and a `design` block in its description, or a charter-like
`design.yaml` drafted by the designer:

```
designs/<initiative>/<epic>/            (meta repo)
  design.yaml        what is being designed (below)
  brand/             brand.json, swatches.png, the source guide's screenshot
  inventory/         current screenshots per screen x viewport, screens.yaml
  fixtures/          frozen data the app and the mockups render
  mockups/           <screen>.html, shared tokens.css, <screen>-<viewport>.png
  rounds/NN/         design rounds: critique.json, notes
  state.json         stage, round, hashes, halt reason
```

```yaml
# designs/<initiative>/<epic>/design.yaml
goal: >
  Give the dashboard a clear, branded interface usable on a phone and a laptop.
repo: heliograph
app:
  profile: dashboard            # sandbox profile that serves the app (image heliograph/browser)
  base_url: http://127.0.0.1:7340
  fixture_cmd: "python3 -m dashboard --project /work/fixture-meta snapshot --json > fixtures/snapshot.json"
  serve_fixture: "python3 -m dashboard serve --snapshot fixtures/snapshot.json"
brand:
  guide: brand/parhelion/style-guide.html   # path in the meta repo; required
  assets: [brand/parhelion/logo.svg, brand/parhelion/fonts/]   # optional
viewports: {phone: 390, desktop: 1280}
screens:                        # filled by the inventory step, edited by the designer, fixed by the gate
  - {id: todo, route: /todo, states: [items, empty]}
  - {id: agents, route: /agents, states: [working, idle], new: true}
off_limits: [routes, form field names, POST endpoints, CSRF and hash checks]   # what the redesign must not change
stop:
  design_rounds: 3              # critique rounds before the gate
  max_rounds: 10                # build rounds, as in the feature loop
  plateau_rounds: 2
usage: {}
```

`off_limits` matters for an existing app: the redesign changes templates and CSS, not behaviour. Existing tests must
keep passing.

## Design stage

Runs before any code changes. A new `designer` role does the work; it writes only under `designs/<initiative>/<epic>/`.

### 1. Brand

The handler renders `brand.guide` in a browser sandbox (network off) and extracts what it can deterministically:

- CSS custom properties (`--*`) on `:root` and any element;
- computed `color`, `background-color`, `border-color`, `font-family`, `font-size`, `font-weight`, `line-height` of
  every element, counted, so the palette and type scale come from what the guide actually uses;
- `@font-face` sources, so fonts can be vendored (the app may not load fonts from the network);
- a full-page screenshot.

The designer turns this into `brand.json`: named tokens (`ink`, `paper`, `accent`, …), the type scale, spacing scale
and usage notes from the guide's prose ("accent only for primary actions"). Every token cites where it came from
(a variable name or the extracted value), so nothing is invented. If the guide has no dark theme, there is none.
Swatches and a type specimen are rendered to `swatches.png` for the gate.

If `brand.guide` is missing or unreadable, the epic parks at once with a question; it never designs from a guessed
brand.

### 2. Inventory

The handler serves the current app on the fixture and screenshots every route it can reach from the navigation, at
each viewport. The designer writes `screens.yaml`: each screen, its purpose, the data it shows (from the fixture), its
actions, and states worth designing (empty, many items, long titles, errors). New screens the goal asks for (for the
dashboard: an Agents list) are added with `new: true`.

The **fixture** is captured once and frozen: realistic, anonymised data with the awkward cases in it (a 120-character
title, 40 todo items, a crashed agent). The app needs a way to serve it (for the dashboard, `serve --snapshot FILE`).
Without a fixture the visual review compares screens with different data and cannot work.

### 3. Mockups and critique

Each design round:

1. The designer writes `mockups/tokens.css` from `brand.json` (custom properties only) and one static HTML file per
   screen state, using only those properties and the fixture's data. No JavaScript frameworks; layout in plain CSS.
2. The handler screenshots every mockup at every viewport and runs the **style checks** (below) on them.
3. A separate **critic** (the `qa` role in a design mode, on its own context, not given the designer's notes) reads
   the screenshots, `brand.json` and `screens.yaml`, and scores each screen on a fixed rubric:

| Criterion | Question |
|---|---|
| Purpose | Can the owner tell in 5 seconds what needs them and what to press? |
| Hierarchy | Is the most important thing the most prominent? Do title, description and id chip read in that order? |
| Brand | Does it look like the guide: colours, type, spacing, tone? |
| Density | Is the information there without crowding? |
| Consistency | Same component, same look, across screens. |
| Phone | Usable at 390 px without horizontal scroll or tiny targets (min 44 px). |
| States | Empty, long and error states designed, not left to chance. |

   Each criterion is `ok`, `weak` or `fail` with a one-line reason and the screenshot it refers to. A `fail` or a
   failed style check is a design finding.
4. The designer revises. The round ends with no design findings, or after `design_rounds`; leftover findings are
   listed at the gate.

### 4. `gate:design`

Filed for the owner with: the brand swatches, one image per screen and viewport (mockup), the before screenshots next
to them, the screen list, open critique notes, and the generated checks. Telegram `View` sends the images as an album;
the dashboard shows them on the gate's card.

- `approved: …` freezes the design: hashes of `design.yaml`, `brand/`, `fixtures/` and `mockups/` go to `state.json`,
  and the build loop starts.
- `revise: <text>` runs another design round with the text as findings (once per text, as elsewhere).

## Build loop

After approval the handler writes a feature charter from the approved design and hands over to the feature loop
(`handlers/feature_loop.py`), so build, integrate, QA, fix rounds, stopping and final integration work as there.
Branch: `feature/<epic>`.

Generated charter:

- **Acceptance cases**: per screen state, a browser case that loads the route on the fixture at each viewport and runs
  the style checks. The existing tests of the repo stay as cases, so behaviour cannot regress.
- **Coverage table**: one row per screen state, mapping to its cases.
- **Metrics**: `visual_delta` per screen and viewport (below), reported every round. No limit by default.
- **Design**: the mockups are the engineer's spec. The engineer gets `tokens.css`, the mockup HTML and PNGs, and
  `brand.json`.

### Style checks (handler, deterministic)

Run on every mockup and every built screen, through a new `hg_browser.audit(page)`:

| Check | Rule | Severity if it fails |
|---|---|---|
| Palette | every computed text, background and border colour is within ΔE2000 ≤ 3 of a token | major |
| Type | every `font-family` is a brand family (fallbacks allowed); every `font-size` is on the type scale ±0.5 px | major |
| Contrast | text against its background ≥ 4.5:1, large text (≥ 24 px, or ≥ 18.66 px bold) ≥ 3:1 (WCAG 2.2 AA) | major |
| Overflow | no horizontal scroll at any viewport (`scrollWidth ≤ clientWidth`) | major |
| Targets | buttons and links ≥ 44 × 44 px at `phone` | minor |
| Fonts local | no request leaves the sandbox; every `@font-face` loads | major |
| Errors | no console errors, page errors or failed requests | blocker |

### Visual review (each QA round)

1. The handler screenshots each built screen state at each viewport on the fixture, and computes `visual_delta`
   against its mockup: the share of 8 × 8 px tiles whose mean colour differs by more than ΔE 10, after aligning the
   two images' heights. Same data in both makes this meaningful; it is a signal, not a pass mark.
2. A reviewer (the critic, design mode) sees each pair side by side, with the delta heat map, and reports differences
   as findings: `major` when layout, hierarchy, a component or an action differs from the mockup; `minor` for spacing,
   alignment and small colour slips the style checks did not catch. Each finding names the screen, viewport and both
   screenshots, as usability findings do now (`qa.py`).
3. Usability exploration runs as today on the real-data profile, if the repo has one.

The fix rounds, minor-round allowance, deferral rule and stop rules are the feature loop's.

### When the mockup is wrong

Building can show that a mockup does not survive real use (a label longer than designed, a state nobody drew). The
engineer does not improvise. It comments `DESIGN: <screen> <what breaks>`; the designer amends the mockup, and the
handler decides:

- **Small** (spacing, wrapping, a missing state drawn in the approved style, no new token or component): the amendment
  is recorded as a choice in the round report and shown at the merge gate. The mockup hash is updated with an entry
  naming the round.
- **Anything else** (a new token, a changed layout or component, a removed element): the loop parks with
  `gate:design` refiled for just that change.

### `gate:build-to-deploy`

As in the feature loop, plus: before and after screenshots per screen and viewport, final `visual_delta` per screen,
style-check results, recorded design amendments, and the command to run the app on the fixture
(`sandbox up <epic>`).

## Roles

| Role | New? | Writes | Notes |
|---|---|---|---|
| designer | new, `roles/designer.yaml` | `designs/<initiative>/<epic>/` only | brand tokens, screens, fixture curation, mockups, amendments |
| qa (design mode) | mode of the existing role | round reports | critique before the gate, visual review after |
| engineer, integrator | existing | product repo | build from the mockups; integrator merges into `feature/<epic>` without a PR |

The designer and the critic are separate dispatches with separate contexts, so the design is not grading itself.

## What needs building

| # | Piece | Where |
|---|---|---|
| 1 | `hg_browser.audit(page)` (style checks) and `hg_browser.shots(routes, viewports)`; add Pillow to the browser image for `visual_delta` | `lib/sandbox/images/browser/` |
| 2 | Brand extraction: `python3 -m campaign.design brand <guide> --out DIR` | `lib/campaign/design.py` (new) |
| 3 | `designer` role yaml | `roles/designer.yaml` |
| 4 | Design stage and `gate:design` in the design handler; inventory, mockup rounds, critique, hashes | `lib/campaign/handlers/design.py` (replaces the stub) |
| 5 | Charter generation and hand-over to the feature loop; visual review step in QA rounds | `handlers/design.py`, `campaign/qa.py` |
| 6 | `DESIGN:` amendment handling | `handlers/design.py`, `handlers/feature_loop.py` |
| 7 | Gate views: images in Telegram `View` (`sendMediaGroup`) and on dashboard cards (serve files under `designs/`) | `lib/channels/view.py`, `lib/dashboard/` |
| 8 | Dashboard pilot prerequisites: `serve --snapshot FILE`, a fixture, an Agents list route | `lib/dashboard/` |

Build order: 1 and 2 first (each testable alone), then 3–4 (the design stage up to the gate), then 5–6, then 7. 8 is
small and goes with the pilot epic.

Done when:

- 1: `audit` reports a seeded off-palette colour, a 3:1 body text, a 500 px-wide element at 390 px, and nothing on a
  page that follows its tokens.
- 2: run on a sample guide, every token in `brand.json` traces to an extracted value.
- 4: a design epic on a two-page fixture app reaches `gate:design` with mockups, critique and swatches, and `revise:`
  runs one more round.
- 5: after approval a seeded mismatch (wrong colour, missing button) is found in round 1 and fixed by round 2.

## Pilot: the dashboard

One `kind:design` epic, `repo:heliograph`, goal "give the dashboard a clear Parhelion Labs interface usable on a phone
and a laptop". Screens: Todo (items, empty), Agents (new list), agent page, Campaigns, campaign page, Epics, issue page,
Search, login. Fixture: a frozen `snapshot --json` of the meta repo, anonymised, with long titles and every agent
state. `off_limits`: routes, POST endpoints and their fields, CSRF and hash checks, JSON twins. Today all styling is
one inline `CSS` string in `lib/dashboard/app.py`; the build moves it to `static/` with `tokens.css`.

The brand guide is the Parhelion Labs style guide. Its path in the meta repo goes in `brand.guide`; fonts it uses must
be copied into `lib/dashboard/static/fonts/` under a licence that allows it.

## Budget and limits

One `usage` budget for the whole epic, as in the feature loop. Design rounds are bounded by `design_rounds` (default
3), build rounds by `max_rounds` (default 10). Screenshots are cheap; the cost is the critic and reviewer reading
images, about (screens × states × viewports) images per round: for the pilot, roughly 11 × 2 = 22 per round.

## Open questions

1. **Where is the style guide?** It is not in the GitHub repos; the default assumption is the Parhelion meta repo.
2. **Who critiques?** Proposed: the `qa` role in a design mode. A separate `critic` role would let it carry design
   directives (for example the rubric) without changing QA.
3. **Dark mode?** Only if the guide has one.
4. **Should a published artifact or a Design canvas be the mockup surface instead of HTML files?** Proposed: HTML files
   in the meta repo, because agents and the sandbox can read them and nothing leaves the machine.
5. **`visual_delta` limit.** Report only at first; set a limit after the pilot shows typical values.
