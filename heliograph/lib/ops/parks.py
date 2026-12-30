from __future__ import annotations

from datetime import datetime, timezone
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


def when(text) -> float | None:
    """An ISO time as a timestamp (no offset: UTC, as br and the campaign write it); None when it is not one."""
    try:
        d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def acted(br: Callable[..., Any], root: Path, ref: str, owner: str, actor: str = "campaign") -> str | None:
    """drop | retry | answer when that was already done to a stopped item, from either front end or by hand, and the
    campaign has not moved it on yet; else None. The driver's own rule (`owner_marker`), read from the issues."""
    from campaign.driver import owner_marker
    found, st = guide.resolve_ref(root, ref), stopped(root, ref)
    if not found or not st:
        return None
    rec, (epic, task, kind) = found[1], st
    if rec.get("seen") is not None:
        did = owner_marker(br, actor, epic, rec)
        return did[0] if did and did[0] != "changed" else None
    # the runner has not taken its baseline yet: only what the owner wrote since the item stopped counts
    since = when(rec.get("parked_at"))

    def said(issue: str) -> list[str]:
        try:
            got = br("show", issue)
            cs = [c for c in (got[0] if isinstance(got, list) else got).get("comments") or [] if isinstance(c, dict)]
        except Exception:  # noqa: BLE001 - as in the driver: an unreadable issue says nothing
            return []
        if since is None:     # minor choice: with no time of the stop either, only a last word of the owner's counts
            cs = cs[-1:]
        out = []
        for c in cs:
            at = when(c.get("created_at"))
            if c.get("author") == owner and (since is None or (at is not None and at >= since - 1)):
                out.append((c.get("text") or "").strip())
        return out

    words = [t.lower().split(None, 1)[0].rstrip(":.!,") for t in said(epic) if t]
    for word in ("drop", "retry"):
        if word in words:
            return word
    return "answer" if kind == "question" and task and said(task) else None


def mark(br: Callable[..., Any], epic: str, owner: str, word: str) -> Outcome:
    return comment(br, epic, owner, word)


def retry(br: Callable[..., Any], epic: str, owner: str) -> Outcome:
    return mark(br, epic, owner, "retry")


def drop(br: Callable[..., Any], epic: str, owner: str) -> Outcome:
    return mark(br, epic, owner, "drop")


def redispatch(run: Callable[[list], str], task: str) -> Outcome:
    script = Path(__file__).resolve().parents[2] / "skills" / "dispatch" / "dispatch.sh"
    return act(f"dispatch.sh --action revise {task}", lambda: run(["bash", str(script), "--action", "revise", task]))


def answer(br: Callable[..., Any], run: Callable[[list], str] | None, task: str, owner: str, text: str,
           wake: Callable[[], object] = lambda: None) -> Outcome:
    """Post the answer, wake the campaign's runner, start the same worker again. The answer stands when the restart
    fails: `state` then says why. The caller holds the lock and has checked `acted`."""
    posted = comment(br, task, owner, text)
    wake()
    if run is None:
        return Outcome(True, posted.message, would=posted.would, state="no runner configured")
    try:
        again = redispatch(run, task)
    except Exception as e:  # noqa: BLE001 - the answer is recorded
        return Outcome(True, posted.message, would=posted.would, state=str(e)[:200])
    return Outcome(again.ok, again.message, would=posted.would + again.would)
