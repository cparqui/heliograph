# Dashboard

A web view of campaigns, beads issues and what is waiting on the owner, with the owner's actions.

```
PYTHONPATH=heliograph/lib uv run --with-requirements heliograph/lib/dashboard/requirements.txt \
  python3 -m dashboard --project . serve [--dry-run]
PYTHONPATH=heliograph/lib python3 -m dashboard --project . snapshot --json
```

Listens on `127.0.0.1:7340`; reach it over an SSH tunnel or Tailscale. `.heliograph/dashboard.yaml`:

```yaml
bind: 127.0.0.1:7340              # any non-loopback address requires auth.token_file
public_url: http://host:7340      # its host is accepted in the Host header
owner: tai                        # default: channels.yaml owner, else continuation.gate_assignee
auth:
  token_file: /path/to/token      # open /login?t=<token> once to get the cookie
```

Allowed Host names are `127.0.0.1`, `localhost`, `[::1]`, the bind address and the host of `public_url`.

## Actions

Todo cards, campaign pages and issue pages have the Telegram bot's verbs, plus Resume for a worker that is out of
budget. They go through `lib/ops/` as the bot's do. A press on something that changed since the page was made is
refused. Every POST carries a CSRF token and GET never acts. With `--dry-run` each verb says what it would run and
changes nothing. A gate button also covers the plan, charter or design documents and the child epics shown on its
card: if one changes, the press is refused. Check merged on a merged gate closes it as
`approved: merged PR <url>`, as the bot does (a blocked gate, or one whose PRs are not all recorded, stays open).
Approve's close reason says `via dashboard` and Revise closes as `revise: <text> (via dashboard)`; Revise and Check
merged also leave a `[via dashboard]` comment. A stopped item of a finished campaign offers only Drop, because no runner would read a retry or an
answer. The `retry`, `drop` and answer comments stay as the
campaign reads them. Actions are appended to `.heliograph/dashboard-actions.jsonl`, which feeds "Cleared today".
Nothing here merges, pushes, deletes branches or drafts campaigns; the only dispatch is the one that follows an
answered question. A stopped item already answered, retried or dropped (here, in Telegram or by hand) is not offered
again until the campaign moves it on. When the log cannot be written, nothing is done. The login token is hidden in
the server's access log.
Resume leaves a `RESUMED` file in the campaign directory, so that a Pause, Resume or Stop button shown before
it is refused. When the campaign is paused, stopped or halted, the outcome says what has to happen first.

Pages: `/todo`, `/campaigns`, `/epics`, `/issues`, `/search?q=`, `/i/<id>` (also `/beads/<id>`),
`/campaigns/<id>`, `/agents/<name>`, `/dispatches/<id>`. JSON: `/api/todo`, `/api/snapshot`, `/i/<id>.json`.

`static/htmx.min.js` is htmx 2.0.4 (0BSD), vendored.

`/campaigns` also lists the `run-epic` records (`campaigns/epic-<id>/`) under Fix runs. Deleted issues have a page so
that quoted ids stay linked, but are left out of lists and search.

br reads a throwaway copy of `.beads/`, so an `issues.jsonl` updated by `git pull` shows up without the
dashboard rewriting the project's database.

A running server rebuilds a snapshot of the project in the background. Todo (also the front page) and the waiting
badge and counts come from it, so they load quickly and can be a few seconds behind; Todo says how old it is.
`/api/todo` is always read on request. A worker in a timed budget wait is not listed, because it resumes by itself.

Pages ask `gh` with a 5 s limit and reuse its answer for 5 s; after a timeout they show the PR state as unknown for
a minute. Every press asks `gh` again.
