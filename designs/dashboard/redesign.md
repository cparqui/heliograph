# Dashboard redesign

The dashboard shows the right data but is hard to read and to find things in. This redesign changes how it looks
and how it is organised. The approved mockups are `mockups/prototype.html` (open it in a browser; data is invented).
They are the visual reference: build what they show. Where this text and the mockups disagree, this text wins.
`dashboard.md` still governs actions, login, CSRF, stale-hash checks, dry run and the JSON endpoints; none of
those change.

## Identity

- Colors (CSS custom properties, no others): ground `#1D2B25`, bar `#14201B`, paper `#F5F0E8`, ink `#1C1A16`,
  gold `#E8C84A` (in progress, waiting on you, primary action), green `#2EAA6E` (done), bad `#F08A6C` (stopped).
- Type: Recursive (SIL OFL), proportional (`MONO 0`) for text, `MONO 1` for ids, logs and the wordmark. The font
  file and its licence are served by the dashboard; the page makes no request to another host. (The mockup loads
  it from a font service; the build must not.)
- Wordmark: `heliograph`, lowercase, gold.

## Screens

| Screen | Content, in order |
|---|---|
| Home | day view; what is waiting for the owner (with anything stopped); the running campaign as lamps |
| Home, nothing waiting | day view; "Nothing needs you" and what is being worked on; lamps |
| Campaigns | every campaign with state and progress |
| Campaign | title and state; pause, stop; day view; steps as lamps; stopped steps with retry and drop; usage; event history in plain words |
| Step (task view) | state, id, repo; actions; why; done when; needs and holds up; documents; parts and who did them; comments and a comment box |
| Agents | day view; what each agent is doing now |
| Agent | day view for that agent; current task; latest log lines; earlier runs; Hindsight link; settings |
| Epics | search; repo filter; grouped by initiative with a done count; finished ones folded |
| Approval | what is being decided; what changes; how it was checked; documents; the actions the gate allows |
| Document | a rendered document by sections; comments per section; the other documents |

Search, login and issue pages keep their function and take the same style.

## Behaviour

- **Day view.** One row per agent that ran today, one row "you". A bar per run, from the dispatch id's time and
  the result's duration (a run without a result extends to now). "you" bars cover the time a gate or question was
  open and assigned to the owner. A line marks now. Each bar says what it was on hover and to a screen reader.
- **Lamps.** One per campaign step, the only step view on a page: merged or done (green), running (gold, glowing),
  waiting for the owner (dashed gold), stopped (bad), not started (outline). Each opens its task view. Every
  state is also written in words.
- **Ids.** Every issue id is shown as a chip. Titles come first.
- **No raw data.** No page shows a field dump, raw JSON or unrendered Markdown. JSON stays at the existing
  `.json` and `/api/` addresses.
- **Projects.** The project name is in the header and the page title. An optional list of other dashboards in
  `.heliograph/dashboard.yaml` (name and URL) makes the header menu; no data crosses projects. The session cookie
  name includes the project, so two dashboards on one host do not sign each other out. A second dashboard is
  started with its own `bind` port.
- **Repos.** Steps, epics and task views show the repo from the `repo:` label.
- **Documents.** Readable: plans and charters of an item, `campaign.yaml`, role and agent settings, sandbox
  settings. Only these, looked up from the item; a request cannot name an arbitrary path, and secrets, `.env`,
  channel settings and token files are never served. A comment on a section is added to the issue the document
  belongs to, quoting the section heading. Where a document has no issue (role, agent, sandbox settings) it is
  read only.
- **Sizes.** Usable at 390 px and 1280 px with no sideways scroll; touch targets at least 44 px; visible keyboard
  focus; text contrast at least 4.5:1.

## Not in this build

Editing documents or settings, a view of sandboxes, per-account usage readings, one view across projects.

## How it is checked

The charter covers each screen and behaviour above at both widths, including: no request leaves the host; ids as
chips; epics grouped; no raw JSON or Markdown on any page; every step opens its task view; a crafted document
request cannot read another file; a section comment appears on the right issue; existing action and security
cases still pass.
