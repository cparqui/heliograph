#!/usr/bin/env python3
"""dev-workflow starter — emit a small "getting started" epic + tasks as
br-importable JSONL.

Purpose: unlike `smoke-test` (a throwaway loop-proof), this starter seeds a
real first initiative skeleton that walks a fresh PM through the heliograph
planning loop on their OWN project: draft in plan mode, materialize with
/file-initiative, birth a worker, dispatch. Pick this starter for a project you
intend to actually run the workflow on.

Invoked by file_starter.sh as:
    python3 dev-workflow.py --prefix=<p> --project-name=<n> --now=<iso8601>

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
    labels = ["heliograph", "starter:dev-workflow"]

    epic_id = f"{p}-onboarding"
    issues = [
        _issue(
            id=epic_id,
            issue_type="epic",
            priority=1,
            now=now,
            labels=labels,
            title=f"Get started with heliograph in {name}",
            description=(
                f"Onboarding epic for {name}'s PM. It walks you through the "
                "heliograph planning loop on a real (small) piece of work, so the "
                "whole design -> build -> deploy shape is exercised once with your "
                "own project. Work the tasks in order; close this epic with "
                f"`/close {epic_id}` once you have your first real initiative "
                "filed and a worker dispatched.\n\n"
                "## What you will learn\n"
                "- How to draft an initiative in built-in plan mode and materialize "
                "it with `/file-initiative`.\n"
                "- How gates (`gate:plan-to-design`, `gate:design-to-build`) bundle "
                "a deliverable + forward plan for your approval.\n"
                "- How to birth an identity and dispatch a worker onto a leaf task."
            ),
        ),
        _issue(
            id=f"{epic_id}.1",
            parent=epic_id,
            issue_type="task",
            now=now,
            labels=labels,
            title="Draft your first initiative in plan mode, then /file-initiative",
            description=(
                "Pick one small, real change you want to make in this project. "
                "Use built-in **plan mode** (`/plan`) to draft it interactively: "
                "scope, a one-paragraph exec summary, the design epic, and any "
                "births you expect. When the draft looks right, run "
                "`/file-initiative` (defaults to the latest `~/.claude/plans/*.md`) "
                "to materialize the approved plan into a design epic + "
                "`gate:plan-to-design`.\n\n"
                "Definition of done: a `designs/<slug>/<topic>.md` exec summary "
                "exists, a design epic is filed, and `gate:plan-to-design` is open "
                "for your approval."
            ),
        ),
        _issue(
            id=f"{epic_id}.2",
            parent=epic_id,
            issue_type="task",
            now=now,
            labels=labels,
            title="Birth a worker identity and dispatch your first leaf task",
            description=(
                "After approving the gate, run `/birth <name>` to create an "
                "engineer identity (and `/onboard <name> engineer` to grant the "
                "role), file a leaf task under your build epic, then `/dispatch "
                "<task-id>` to put the worker on it. Watch progress with "
                "`/supervise`.\n\n"
                "Definition of done: an identity exists under `.claude/agents/`, a "
                "worker was dispatched onto a leaf task, and `/supervise` shows the "
                "in-flight work."
            ),
        ),
    ]

    for rec in issues:
        sys.stdout.write(json.dumps(rec) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
