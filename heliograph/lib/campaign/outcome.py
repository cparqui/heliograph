"""An experiment that ran is closed in beads with `outcome:met` or `outcome:not-met`; crashed or halted series stay open.

Beads only unblocks dependents of a *closed* issue, so "ran, did not meet the goal" is a closed epic with a label.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from . import store

MET, NOT_MET = "outcome:met", "outcome:not-met"
REOPENED = "reopened.json"      # <campaigns root>: {epic: [campaign ids whose records of it no longer count]}


class Refused(RuntimeError):
    pass


def _one(x: Any) -> dict:
    return (x[0] if x else {}) if isinstance(x, list) else (x or {})


def _show(br: Callable[..., Any], iid: str) -> dict:
    try:
        return _one(br("show", iid))
    except Exception:  # noqa: BLE001
        return {}


def _actor(actor: str | None) -> list[str]:
    return ["--actor", actor] if actor else []


def _children(br: Callable[..., Any], epic: dict) -> list[dict]:
    kids = [_show(br, d["id"]) for d in epic.get("dependents") or [] if d.get("dependency_type") == "parent-child"]
    return [k for k in kids if k and k.get("issue_type") not in ("epic", "gate")]


def open_blockers(br: Callable[..., Any], issue: dict) -> list[str]:
    """Titles of what stops beads from closing `issue`: its open blockers and those of its parent epics."""
    out: list[str] = []
    seen: set[str] = set()
    while issue and issue.get("id") not in seen:
        seen.add(issue.get("id"))
        parent = issue.get("parent")
        for d in issue.get("dependencies") or []:
            if d.get("dependency_type") == "parent-child":
                parent = parent or d.get("id")
            elif d.get("status") != "closed":
                out.append(f"{d.get('title') or d['id']} ({d['id']})")
        issue = _show(br, parent) if parent else {}
    return list(dict.fromkeys(out))


EARLY_GATES = {"gate:charter", "gate:plan"}       # reading and approving these starts no work by itself


def deferred_blockers(br: Callable[..., Any], gate: dict) -> list[str]:
    """What the work behind a charter or plan gate still waits on, when the gate can be approved anyway: the tracker
    blocks it only because its epic is blocked (closing it then takes `br close --force`). Else []."""
    labels = set(gate.get("labels") or [])
    own = any(d.get("dependency_type") != "parent-child" and d.get("status") != "closed"
              for d in gate.get("dependencies") or [])
    if own or not labels & EARLY_GATES or "gate:build-to-deploy" in labels:
        return []
    return open_blockers(br, gate)


def approval_blockers(br: Callable[..., Any], gate: dict) -> list[str]:
    """What stops the owner from approving `gate` now."""
    return [] if deferred_blockers(br, gate) else open_blockers(br, gate)


def approved_charter(br: Callable[..., Any], epic: dict) -> bool:
    """Does the epic hold a closed charter gate that did not ask for a revision?"""
    for d in epic.get("dependents") or []:
        g = _show(br, d["id"]) if d.get("dependency_type") == "parent-child" else {}
        if "gate:charter" in (g.get("labels") or []) and g.get("status") == "closed" \
                and not str(g.get("close_reason") or "").lower().startswith("revise"):
            return True
    return False


def blocked_words(blockers: list[str]) -> str:
    return "Can't be approved yet: it waits on " + ", ".join(blockers) + ", still open in the tracker."


def unmet_inputs(br: Callable[..., Any], epic_id: str | None) -> str:
    """Plain words about the inputs of `epic_id` that ran but did not meet their goal ('' when none)."""
    out = []
    for d in (_show(br, epic_id) if epic_id else {}).get("dependencies") or []:
        if d.get("dependency_type") == "parent-child":
            continue
        dep = _show(br, d["id"])
        if NOT_MET in (dep.get("labels") or []):
            out.append(f"Note: the input \"{dep.get('title') or d['id']}\" ({d['id']}) ran but did not meet its goal"
                       + (f": {dep['close_reason']}" if dep.get("close_reason") else "."))
    return "\n".join(out)


def _close(br: Callable[..., Any], issue: dict, label: str, reason: str, actor: str | None) -> None:
    iid = issue["id"]
    br("label", "add", iid, "-l", label, *_actor(actor), json=False)
    err = ""
    try:
        br("close", iid, "--reason", reason, *_actor(actor), json=False)
    except Exception as exc:  # noqa: BLE001
        err = str(exc)
    if _show(br, iid).get("status") != "closed":
        br("label", "remove", iid, "-l", label, *_actor(actor), json=False)
        why = open_blockers(br, _show(br, iid))
        raise Refused(f"the tracker would not close {iid}: "
                      + ("it waits on " + ", ".join(why) if why else err or "it still has open items under it"))


def record(br: Callable[..., Any], epic_id: str, met: bool, reason: str, actor: str | None = None) -> bool:
    """Close the epic's tasks, then the epic, with the outcome label. False if it was already closed."""
    epic = _show(br, epic_id)
    if not epic:
        raise Refused(f"cannot read {epic_id}")
    if epic.get("status") == "closed":
        return False
    label = MET if met else NOT_MET
    text = f"{label}: {reason}"
    for kid in _children(br, epic):
        if kid.get("status") != "closed":
            _close(br, kid, label, text, actor)
    _close(br, epic, label, text, actor)
    return True


def listing(br: Callable[..., Any], initiative: str | None = None) -> list[dict]:
    """Closed experiments that did not meet their goal."""
    args = ["list", "--type", "epic", "--status", "closed", "--limit", "0", "--label", NOT_MET]
    res = br(*args, *(["--label", f"initiative:{initiative}"] if initiative else []))
    return list((res.get("issues") if isinstance(res, dict) else res) or [])


def reopened(root: Path) -> dict[str, list[str]]:
    p = Path(root) / REOPENED
    return json.loads(p.read_text()) if p.exists() else {}


def reopen(br: Callable[..., Any], root: Path, epic_id: str, idea: str, series: str | None = None,
           actor: str | None = None, resume: bool = False) -> None:
    """Reopen a not-met experiment so the next pull can take it. A new series is required: the old one has already
    halted and would only be closed again with the same result. History (comments, old campaigns) is kept.

    `resume` keeps the series instead, to continue a finished single series into the series loop."""
    epic = _show(br, epic_id)
    if NOT_MET not in (epic.get("labels") or []):
        raise Refused(f"{epic_id} is not closed as {NOT_MET}")
    desc = epic.get("description") or ""
    block = re.search(r"```campaign\n.*?```", desc, re.S)
    old = re.search(r"\bseries:[ \t]*([\w.-]+)", block.group(0)) if block else None
    if resume:
        if not old or (series and series != old.group(1)):
            raise Refused("--resume continues the epic's own series: it needs one, and takes no other --series")
        series = old.group(1)
    elif not series or (old and old.group(1) == series):
        raise Refused("give the new idea a new series name (--series)")
    if old:
        new_block = block.group(0).replace(old.group(0), f"series: {series}")
        desc = desc.replace(block.group(0), new_block)
    else:
        desc += f"\n\n```campaign\nseries: {series}\n```\n"
    was = epic.get("close_reason") or "no close reason recorded"
    for issue in [epic, *_children(br, epic)]:
        if NOT_MET in (issue.get("labels") or []):
            br("reopen", issue["id"], *_actor(actor), json=False)
            br("label", "remove", issue["id"], "-l", NOT_MET, *_actor(actor), json=False)
    br("update", epic_id, "--description", desc, *_actor(actor), json=False)
    br("comments", "add", epic_id, "--actor", actor or "campaign", "--message",
       f"campaign reopened with series {series}. New idea: {idea}. Earlier result: {was}", json=False)
    data = reopened(root)
    data[epic_id] = store.list_ids(root)
    Path(root).mkdir(parents=True, exist_ok=True)
    (Path(root) / REOPENED).write_text(json.dumps(data, indent=2))
