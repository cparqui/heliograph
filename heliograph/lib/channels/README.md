# channels — Telegram gate bridge

Sends heliograph notifications to your phone and lets you answer `br` gates from there.
Stdlib only. Outbound HTTPS long-polling (`getUpdates`): no webhook, no open port.

## Setup

1. **Create the bot.** In Telegram, open `@BotFather` → `/newbot` → pick a name and username. Copy the token it prints.
2. **Find your chat id.** Send any message to your new bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser (or `curl`) and read `message.chat.id`
   (a number; for a private chat it equals your user id). Use a *private* chat with the bot, not a group:
   the allowlist is per chat, so everyone in an allowlisted group could press the buttons.
3. **Store the token** (never commit it): either `export HELIOGRAPH_TELEGRAM_TOKEN=...`, or
   `install -m 600 /dev/null ~/.config/heliograph/telegram.token`, write the token into it, and set `token_file`.
   A group/world-readable token file triggers a warning. The token is never logged or put in error messages.
4. **Configure** `<project>/.heliograph/channels.yaml` (see `examples/channels.yaml`):

   ```yaml
   channel: telegram
   owner: tai                 # br assignee whose open gates are sent
   allowed_chats: [123456789] # anything from other chats is ignored (and counted/logged)
   token_env: HELIOGRAPH_TELEGRAM_TOKEN   # optional
   token_file: ~/.config/heliograph/telegram.token  # optional
   campaigns_dir: campaigns   # optional; used by /pause
   initiatives: [campaign-driver, amoeba-roadmap]   # required (see Scope)
   ```
   `allowed_chats` must be non-empty or the bot refuses to start. So must `initiatives` (or a campaign config to
   derive it from, see Scope).

## Scope

Only gates labelled `initiative:<slug>` with `<slug>` in `initiatives` are handled. Every other gate is ignored
everywhere: not sent, not in `/gates`, not counted in `/todo`, no button works on it (a press on an old message
for such a gate answers "not a campaign gate"). One predicate (`bridge.in_scope`) is applied wherever open gates
are read, so the paths cannot drift.

- Key missing: the set is derived from the `initiative:` values (slug or list) of `<project>/.heliograph/campaign*.yaml`.
- Key missing and no campaign config has one: the bot **refuses to start**, naming `initiatives`.
- `initiatives: ["*"]` is the explicit opt-in for every gate.
- On start, entries in `channels-state.json` for gates outside the set are dropped.

## Usage

Run from the project root (or set `HELIOGRAPH_META_REPO`), with `heliograph/lib` on `PYTHONPATH`:

```
python3 -m channels serve --channel telegram   # loop: push new/changed gates, handle replies
python3 -m channels gates                      # one pass: send new/changed gates
python3 -m channels send --file DIGEST.md      # send a notification
```

`send` takes the summary from stdin when piped, else from `--file`. It is the target of campaign's
`report.notify_cmd` (campaign runs `bash -c <cmd> campaign-notify <digest-path>` with the summary on stdin):

```yaml
# .heliograph/campaign.yaml
report:
  notify_cmd: 'PYTHONPATH=/path/to/heliograph/lib python3 -m channels --project /path/to/project send --file "$1"'
```

## Gates

Each open gate assigned to `owner` is sent once with **Approve** / **Revise** buttons (resent only if the
gate's title/description/updated_at changed). Callback data is `g:<gate_id>:<a|r>:<h8>`, where `h8` is a hash of
the gate's content; a press whose hash no longer matches (or whose gate is closed) is rejected with
"this gate changed, see the new message".

- Approve → `br close <id> --reason "approved: via telegram"`
- Revise → the bot asks (force-reply); your reply → `br close <id> --reason "revise: <text>"`
- Plain-text reply to a gate message → `br comments add <id>`

Commands: `/gates` (resend all open gates), `/view <gate-id>` (read the deliverable, see below), `/status` (`campaign status --json`), `/pause <campaign-id>`
(writes `<campaigns_dir>/<id>/PAUSE`), `/help`.

State lives in `.heliograph/channels-state.json` (sent gates, message→task map) and
`.heliograph/telegram.offset` (update offset). Run a single `serve` instance per bot.

## systemd user service

See `examples/heliograph-channels.service`. Install to `~/.config/systemd/user/`, edit the paths, then
`systemctl --user daemon-reload && systemctl --user enable --now heliograph-channels`
(`loginctl enable-linger $USER` to survive logout). Logs: `journalctl --user -u heliograph-channels -f`.

## Development

`FileChannel` (`--channel file`, config `out:` / `inbox:`) writes JSON lines / stdout and reads replies from a
JSONL inbox; tests inject a fake HTTP transport and a fake `br` (`tests/channels/`).

## Guides and buttons

Every gate message carries the same numbered guide as `campaign todo`. `/todo` sends one message listing the to-do
items with one button per item (titles, 8 per page); tapping one sends that item in full with its action buttons
(`t:i:<key>` / `t:p:<page>` callbacks; an item that changed or vanished since is answered with "Nothing was
recorded"). Retry/Drop/Answer always act on the current campaign's record of an item (running, else newest).
Buttons use `g:<id>:<verb>:<h8>` (the hash rejects stale buttons; only allowlisted chats are heard):
gate `Approve`/`Revise`/`Check merged` (+ an `Open PR` URL button; Approve is offered only once the PR is MERGED and
is re-checked on press via `gh pr view N --json state`; if `gh` is unavailable it warns but allows), draft
`Approve campaign` then `Start campaign` (detached `campaign run`, log in `<campaign>/run.log`), running `Status`/`Pause`,
paused `Resume`, parked `Retry next campaign`. After a press the message is edited to show the outcome and next step.
Buttons never merge, push or delete, and no message contains the bot token.
Each refresh (the gate scan, `/todo`, `Check merged`) also approves a `gate:build-to-deploy` gate whose PRs are all
merged and says so; see "Merging approves" in `lib/campaign/USAGE.md`.

## View: read the deliverable before approving

Every gate message carries `View` (`g:<gate>:view:<h8>`, same stale-hash check as Approve/Revise); `/view <gate-id>` does the
same for any open gate in scope, and a draft campaign has `View` too. `View` always sends what is being decided (the
gate's own text in full) and how to answer for that type, after any files behind it. A missing file is said in a note;
an unknown gate type shows its description. The meta repo has no remote, so the content is
sent in the chat: a text of at most 3500 characters is a message (split at paragraph boundaries), a longer file is sent
with `sendDocument` (filename = the file name).

| gate | what is sent |
|---|---|
| `gate:plan` | the plan document named in the description, plus the `Child epics (...)` list |
| `gate:charter` | from the lab branch `charter/<series>` (read with git): `git diff --stat main...charter/<series>`, `goals.yaml`, charter README/notes, the scorer (`score*.py`) |
| series change (`gate:charter`) | `goals.yaml`, notes and scorer from the series directory |
| feature charter (`gate:charter`) | `features/<epic>/charter.yaml` |
| `gate:plan-to-design`, `gate:design`, `gate:design-to-build` | the `designs/...md` files the gate names |
| `gate:build-to-deploy` | the PR link and its title |
| `gate:campaign-next`, any other | the gate's text only |

Only files inside the meta repo (plan) or an allowlist of names on the charter branch are read; any other path is refused,
and held-out data under `protected/` (gold sets, hashes, anything but the scorer script) is never sent. The lab repo is
`lab_root` from a campaign budget, else `$HELIOGRAPH_LAB_ROOT`, else the sibling `<meta>-lab`. A deliverable that cannot be
found is reported in words.

### What a watcher must put in a gate message

The local watcher (`campaigns/notify_watch.py`) is not part of this repo. For `View` to find the deliverable, the gate it
files or announces needs (in its `description`, or title/comments):

- `gate:plan`: label `gate:plan` and the plan path relative to the meta repo, `designs/<initiative>/<epic>-plan.md`;
  optionally a `Child epics (N)` paragraph with one `- <id> — <title>` line per epic.
- `gate:charter`: label `gate:charter` and the branch `charter/<series>` written out in the description.
- `gate:build-to-deploy`: label `gate:build-to-deploy` and the PR URL (`https://github.com/<owner>/<repo>/pull/<n>`).

## Plain-language status (`describe.py`)

`/status` (and the campaign's Status button) reads `campaigns/` directly and never prints beads ids in the body:

- A campaign that is running, waiting on gates, paused, or halted "awaiting human" is shown **alone**: a headline
  (`Amoeba campaign, 20 Dec 16:05: running 3h20m, 2 of 4 done, waiting on you for 2 approvals`), then one line per
  **epic** (`E3: Round runner: running round 6 of 10`), and a final `(c-...)` suffix. The plan, plan-gate and epic nodes of
  one epic (or charter, charter-gate and experiment) are ONE line carrying the furthest stage reached (`P0 Phase 0 build:
  plan waiting for your approval`, `... plan approved, build running`, `A0.3 ...: charter being drafted`); the headline
  counts epics, not nodes, and a plan never reads `done` until the epic is built. Epics that have not started are one last
  line, `Waiting for earlier steps (11): A0.1, A0.2, ...`. A roadmap id is shown once, spelled `A0.3`.
- Otherwise: `No campaign running.` and the last 3 campaigns as one short paragraph each (when it ended, items
  finished/stopped, the one thing that needs you).
- Campaigns are named by initiative + start time. `Bridge(now=...)` injects the clock for tests.

`describe.describe_item(item, beads_lookup)` returns `"<title>: <what it is doing now>"` and is meant to be reused by the
watcher's PARKED / FAILED / DONE messages (the watcher, `campaigns/notify_watch.py`, lives outside this repo):

```python
from channels.describe import describe_item, failure_text
line = describe_item({**node, **state["items"][node_id]}, lambda i: issue_dict_or_None(i))
```

- `item` is the campaign node (`id`, `kind`, `stage`, `epic`, `title`, `roadmap`) merged with its state record
  (`status`, `reason`, `awaiting`, optional `round`/`max_rounds`/`worker`/`blocked_by`). Stage suffixes `#plan`,
  `#plan-gate`, `#charter`, `#charter-gate` map to `plan being drafted by <worker>`, `waiting for your approval of the
  plan`, `drafting its charter`, `waiting for your approval of the charter`.
- `beads_lookup(id) -> {"title", "labels"} | None` supplies the epic title and its `roadmap:<id>` label; a lookup that
  raises is treated as unknown.
- `failure_text(reason, log_path)` gives the last exception line plus `details: <log path>`; a traceback is never sent.
