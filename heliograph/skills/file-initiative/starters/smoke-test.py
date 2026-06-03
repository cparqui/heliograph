#!/usr/bin/env python3
"""smoke-test starter — emit a tiny epic + 2 trivial tasks as br-importable JSONL.

Purpose: give a freshly-bootstrapped project something in `br ready` that
exercises the whole heliograph loop end-to-end (dispatch -> ready_for_merge
hand-off -> /supervise -> /close) WITHOUT touching real product code. Pick this
starter for a clean project you just want to prove the workflow on.

Invoked by file_starter.sh as:
    python3 smoke-test.py --prefix=<p> --project-name=<n> --now=<iso8601>

Output: one JSON object per line on stdout (the br wire format), ready to append
to .beads/issues.jsonl and import via `br sync --import-only`. Epic membership is
encoded the way br encodes it: a child id of the form `<epic-id>.N` plus a
`parent-child` dependency record pointing at the epic.
"""

import argparse
import json
import sys


def _issue(*, id, title, description, issue_type, now, priority=2,
           labels=None, parent=None):
    rec = {
        "id": id,
        "title": title,
        "description": description,
        "status": "open",
        "priority": priority,
        "issue_type": issue_type,
        "created_at": now,
        "updated_at": now,
        "source_repo": ".",
        "compaction_level": 0,
        "original_size": 0,
    }
    if labels:
        rec["labels"] = labels
    if parent:
        rec["dependencies"] = [{
            "issue_id": id,
            "depends_on_id": parent,
            "type": "parent-child",
            "created_at": now,
            "created_by": "heliograph",
            "metadata": "{}",
            "thread_id": "",
        }]
    return rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--project-name", required=True)
    ap.add_argument("--now", required=True)
    args = ap.parse_args()

    p = args.prefix
    name = args.project_name
    now = args.now
    labels = ["heliograph", "starter:smoke-test"]

    epic_id = f"{p}-smoke"
    issues = [
        _issue(
            id=epic_id,
            issue_type="epic",
            priority=1,
            now=now,
            labels=labels,
            title=f"Smoke test: verify the heliograph loop in {name}",
            description=(
                f"Throwaway epic to prove the heliograph dispatch loop works in "
                f"{name} end-to-end. No product code is touched. Once both tasks "
                f"round-trip cleanly, close this epic with `/close {epic_id}` (or "
                f"`br close {epic_id}`) and delete it — it has served its purpose.\n\n"
                "## Acceptance\n"
                "- A worker can be dispatched onto a task and hand it back via "
                "`ready_for_merge`.\n"
                "- `/supervise` shows the in-flight task while it runs.\n"
                "- `/close` (or `br close`) closes the epic when both tasks are done."
            ),
        ),
        _issue(
            id=f"{epic_id}.1",
            parent=epic_id,
            issue_type="task",
            now=now,
            labels=labels,
            title="Smoke: dispatch a trivial worker and confirm the hand-off",
            description=(
                "Dispatch this task to any engineer identity (`/dispatch "
                f"{epic_id}.1`). The worker only needs to leave a short progress "
                "comment and transition the task to `ready_for_merge` — nothing "
                "else. Success = the engineer->integrator hand-off works and the "
                "dispatch envelope reached the worker.\n\n"
                "Definition of done: a progress comment exists on this task and "
                "its status reached `ready_for_merge`."
            ),
        ),
        _issue(
            id=f"{epic_id}.2",
            parent=epic_id,
            issue_type="task",
            now=now,
            labels=labels,
            title="Smoke: confirm /supervise and /close round out the loop",
            description=(
                "With the epic open and at least one task in flight, run "
                "`/supervise` and confirm it surfaces this epic's open work. Then, "
                "after both smoke tasks are done, run `/close "
                f"{epic_id}` and confirm the epic closes cleanly.\n\n"
                "Definition of done: `/supervise` listed the in-flight task and "
                f"`/close {epic_id}` closed the epic."
            ),
        ),
    ]

    for rec in issues:
        sys.stdout.write(json.dumps(rec) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
