"""Pull the next campaign: rank ready epics and freeze the top ones into a draft campaign.yaml."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from . import store
from .decisions import DecisionLog, iso
from .epic import Candidate, candidate
from .ranking import rank


def _issues(x: Any) -> list[dict]:
    if isinstance(x, dict):
        x = x.get("issues", [])
    return list(x or [])


def _one(x: Any) -> dict:
    return (x[0] if x else {}) if isinstance(x, list) else (x or {})


def has_charter_task(br: Callable[..., Any], issue: dict) -> bool:
    """A charter task exists: label charter:drafted, or a (open or closed) role:researcher child task."""
    if "charter:drafted" in (issue.get("labels") or []):
        return True
    for d in issue.get("dependents") or []:
        if d.get("dependency_type") != "parent-child":
            continue
        try:
            child = _one(br("show", d["id"]))
        except Exception:  # noqa: BLE001 - an unreadable child is not evidence of a charter task
            continue
        if "role:researcher" in (child.get("labels") or []):
            return True
    return False


def ready_candidates(br: Callable[..., Any], cfg: dict, exclude: set[str]) -> list[Candidate]:
    """Open epics of the initiative whose own (non parent-child) dependencies are all closed.

    `br ready` is not used: br counts an epic's open children as blockers, so an epic that is
    being worked on never appears there. Parent-child edges are ignored here on purpose.
    """
    if not cfg.get("initiative"):
        raise SystemExit("campaign: set `initiative: <slug>` in .heliograph/campaign.yaml "
                         "(pulling from every initiative is refused for unattended runs)")
    args = ["list", "--type", "epic", "--status", "open", "--limit", "0",
            "--label", f"initiative:{cfg['initiative']}"]
    cands = []
    for issue in _issues(br(*args)):
        if issue.get("id") in exclude or set(issue.get("labels") or []) & set(cfg.get("exclude_labels") or []):
            continue
        full = _one(br("show", issue["id"]))
        need = cfg.get("charter_required_label")
        if need and need in (issue.get("labels") or []) and not has_charter_task(br, full):
            continue  # needs a charter and nobody has drafted one: a human files the researcher task
        real = lambda deps: [d for d in deps or [] if d.get("dependency_type") != "parent-child"]  # noqa: E731
        if any(d.get("status") != "closed" for d in real(full.get("dependencies"))):
            continue  # waiting on another epic or a gate
        unblocks = sum(1 for d in real(full.get("dependents")) if d.get("status") != "closed")
        c = candidate({**issue, **full, "_unblocks": unblocks}, cfg["work_weights"])
        if c.kind is None and cfg.get("require_kind", True):
            continue  # no kind: label means no handler; a human files these, the campaign does not guess
        cands.append(c)
    return cands


def pull(root: Path, cfg: dict, br: Callable[..., Any], now: float, save: bool = True) -> dict | None:
    """Return a draft campaign dict (saved under root unless save=False), or None if nothing is ready."""
    exclude = store.excluded_epics(root, retry_parked=bool(cfg.get("retry_parked", False)))
    cands = ready_candidates(br, cfg, exclude)
    if not cands:
        return None
    ranked = rank(cands, store.history(root), cfg["ranking"].get("alternate_tracks", True))
    size = cfg["campaign"]
    items, total, skipped = [], 0.0, []
    for r in ranked:
        c = r.cand
        if len(items) >= size["max_items"] or (items and total + c.work > size["max_work"]):
            skipped.append({"epic": c.id, "why": "campaign size cap"})
            continue
        items.append({"epic": c.id, "title": c.title, "kind": c.kind, "track": c.track,
                      "roadmap": c.roadmap, "work": c.work, "series": c.series})
        total += c.work
    cid = store.new_id(root, now)
    camp = {"id": cid, "created": iso(now), "policy": cfg["continuation"]["policy"],
            "budget": cfg["budget"], "items": items, "total_work": round(total, 3)}
    if save:
        cdir = Path(root) / cid
        store.save_campaign(cdir, camp)
        store.save_state(cdir, {"status": "draft", "items": {}, "drafted": iso(now)})
        DecisionLog(cdir, now=lambda: now).decision(
            "pull", f"drafted {cid} with {len(items)} item(s), work {total:g}",
            "Ranked ready epics by phase, track balance, unblock count and work.",
            candidates=[{"epic": r.cand.id, "kind": r.cand.kind, "key": list(r.key), "why": r.reasons}
                        for r in ranked],
            chosen=[i["epic"] for i in items], skipped=skipped,
            would_change_if="a gate closes, beads dependencies change, or the owner pins an item")
    return camp
