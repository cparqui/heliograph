# Dashboard

A read-only web view of campaigns, beads issues and what is waiting on the owner.

```
PYTHONPATH=heliograph/lib uv run --with-requirements heliograph/lib/dashboard/requirements.txt \
  python3 -m dashboard --project . serve [--dry-run]
PYTHONPATH=heliograph/lib python3 -m dashboard --project . snapshot --json
```

Listens on `127.0.0.1:7340`. Set `bind: host:port` in `.heliograph/dashboard.yaml` to change it. There is no
login, so reach it over an SSH tunnel or Tailscale and do not bind it to a shared network.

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
