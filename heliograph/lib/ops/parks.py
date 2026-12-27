from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from campaign import guide, store as cstore

from . import Outcome, act
from .gates import comment


def stopped(root: Path, ref: str) -> tuple[str, str, str] | None:
    """(epic, task, kind) of a stopped campaign item, from the campaign's state."""
    found = guide.resolve_ref(root, ref)
    if found:
        cdir, rec = root / found[0], found[1]
        if rec.get("status") in ("parked", "failed"):
            it = next((i for i in cstore.load_campaign(cdir)["items"] if cstore.nid(i) == ref), None)
            task = next((a[5:] for a in rec.get("artifacts") or [] if a.startswith("task:")), "")
            return (it["epic"] if it else ref), task, rec.get("kind") or "other"
    return None


def mark(br: Callable[..., Any], epic: str, owner: str, word: str) -> Outcome:
    return comment(br, epic, owner, word)


def retry(br: Callable[..., Any], epic: str, owner: str) -> Outcome:
    return mark(br, epic, owner, "retry")


def drop(br: Callable[..., Any], epic: str, owner: str) -> Outcome:
    return mark(br, epic, owner, "drop")


def redispatch(run: Callable[[list], str], task: str) -> Outcome:
    script = Path(__file__).resolve().parents[2] / "skills" / "dispatch" / "dispatch.sh"
    return act(f"dispatch.sh --action revise {task}", lambda: run(["bash", str(script), "--action", "revise", task]))


def answer(br: Callable[..., Any], run: Callable[[list], str], task: str, owner: str, text: str) -> Outcome:
    posted = comment(br, task, owner, text)
    again = redispatch(run, task)
    return Outcome(again.ok, again.message, would=posted.would + again.would)
