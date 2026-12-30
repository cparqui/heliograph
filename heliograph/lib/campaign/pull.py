"""Pull the next campaign: rank epics and freeze the top ones, with their whole dependency closure, into a draft.

A campaign is a subgraph of nodes (see USAGE.md, "Campaign subgraph"):

  * epic nodes    id = epic id, kind = the epic's kind: label
  * stage nodes   `<epic>#plan`, `<epic>#charter` for epics labelled needs:plan / needs:charter
  * gate nodes    `<epic>#plan-gate`, `<epic>#charter-gate` (awaited human approvals), and an already-open
                  gate task that blocks a member (id = the gate's own id)

Seeds are ranked as before but need not be unblocked: each seed is pulled together with its transitive open
blockers (parent-child edges ignored) and the stage nodes of every member. A closure is added atomically.
"""
from __future__ import annotations

import heapq
from pathlib import Path
from typing import Any, Callable

from . import estimate, store
from .config import initiatives
from .decisions import DecisionLog, iso
from .epic import Candidate, candidate
from .ranking import rank

STAGES = (("plan", "needs:plan"), ("charter", "needs:charter"))


def _issues(x: Any) -> list[dict]:
    if isinstance(x, dict):
        x = x.get("issues", [])
    return list(x or [])


def _one(x: Any) -> dict:
    return (x[0] if x else {}) if isinstance(x, list) else (x or {})


def _real(deps: Any) -> list[dict]:
    return [d for d in deps or [] if d.get("dependency_type") != "parent-child"]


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


def assess(full: dict, cfg: dict) -> tuple[Candidate | None, str | None]:
    """(candidate, None) for an epic that may be pulled, else (None, why not)."""
    labels = set(full.get("labels") or [])
    hold = labels & set(cfg.get("exclude_labels") or [])
    if hold:
        return None, f"label {sorted(hold)[0]}"
    unblocks = sum(1 for d in _real(full.get("dependents")) if d.get("status") != "closed")
    c = candidate({**full, "_unblocks": unblocks}, cfg["work_weights"])
    if c.kind is None:
        return (None, "no kind: label") if cfg.get("require_kind", True) else (c, None)
    if c.kind not in (cfg.get("kinds") or []):
        return None, f"unknown kind {c.kind!r}"
    return c, None


def ready_candidates(br: Callable[..., Any], cfg: dict, exclude: set[str],
                     why: dict[str, str] | None = None) -> list[Candidate]:
    """Open epics of the initiative(s) that may be seeds. Unlike `br ready`, an epic whose blockers are still open IS a
    candidate (its blockers are pulled with it), and so is one with open children. `why` collects the reason
    each other epic was left out."""
    slugs = initiatives(cfg)
    if not slugs:
        raise SystemExit("campaign: set `initiative: <slug>` (or a list of slugs) in .heliograph/campaign.yaml "
                         "(pulling from every initiative is refused for unattended runs)")
    why = why if why is not None else {}
    args = ["list", "--type", "epic", "--status", "open", "--limit", "0", "--label"]
    found: dict[str, dict] = {}  # one query per initiative: repeated --label would mean "all of them"
    for slug in slugs:
        for issue in _issues(br(*args, f"initiative:{slug}")):
            found.setdefault(issue.get("id"), issue)
    cands = []
    for eid, issue in found.items():
        if eid in exclude:
            why[eid] = "already in an unfinished campaign, or done/parked/failed in an earlier one"
            continue
        c, reason = assess({**issue, **_one(br("show", eid))}, cfg)
        if c is None:
            why[eid] = reason or "excluded"
            continue
        cands.append(c)
    return cands


class _Graph:
    """Lazy, cached read of epics, gates and their blockers from beads."""

    def __init__(self, br: Callable[..., Any], cfg: dict, exclude: set[str]):
        self.br, self.cfg, self.exclude = br, cfg, exclude
        self.issues: dict[str, dict] = {}
        self.cands: dict[str, Candidate] = {}

    def show(self, iid: str) -> dict:
        if iid not in self.issues:
            self.issues[iid] = _one(self.br("show", iid))
        return self.issues[iid]

    def blockers(self, iid: str) -> list[str]:
        """Open blockers of `iid` and of its parent epics: beads holds a child of a blocked epic back too."""
        out: list[str] = []
        seen: set[str] = set()
        cur: str | None = iid
        while cur and cur not in seen:
            seen.add(cur)
            deps = self.show(cur).get("dependencies") or []
            out += [d["id"] for d in _real(deps) if d.get("status") != "closed"]
            cur = next((d["id"] for d in deps if d.get("dependency_type") == "parent-child"), None)
        return [b for b in dict.fromkeys(out) if b not in seen]

    def closure(self, seed: str) -> tuple[list[str], str | None]:
        """Members in dependency-first order (blockers before dependents), or (…, why the seed cannot be pulled)."""
        order: list[str] = []
        seen: set[str] = set()

        def visit(iid: str, via: str) -> str | None:
            if iid in seen:
                return None
            seen.add(iid)
            full = self.show(iid)
            if not full:
                return f"{via} blocked by {iid}, which cannot be read"
            typ = full.get("issue_type")
            if typ == "epic":
                if iid in self.exclude and iid != seed:
                    return f"blocker {iid} is already in a campaign or finished one"
                c, why = assess(full, self.cfg)
                if c is None:
                    return f"blocker {iid} is excluded ({why})" if iid != seed else why
                self.cands[iid] = c
                for b in self.blockers(iid):
                    bad = visit(b, iid)
                    if bad:
                        return bad
            elif typ != "gate":
                return f"blocker {iid} is a {typ or 'issue of unknown type'}, not an epic or gate"
            order.append(iid)
            return None

        bad = visit(seed, seed)
        return ([] if bad else order), bad


def _stage_nodes(c: Candidate, cfg: dict, charter_after: list[str] | None = None) -> tuple[list[dict], list[str]]:
    """Stage + gate nodes in front of epic `c`; second value = the node ids the epic must come `after`.
    `charter_after` are extra nodes the charter stage waits for (see `_charter_waits`)."""
    nodes: list[dict] = []
    prev: list[str] = []
    sw = cfg.get("stage_work") or {}
    for stage, label in STAGES:
        if label not in c.labels or (stage == "charter" and c.kind == "feature"):  # feature.run has its own
            continue
        sid, gid = f"{c.id}#{stage}", f"{c.id}#{stage}-gate"
        base = {"epic": c.id, "track": c.track, "roadmap": c.roadmap, "series": c.series}
        after = list(dict.fromkeys(prev + (charter_after or []))) if stage == "charter" else list(prev)
        nodes.append({"id": sid, "kind": stage, "stage": stage, "after": after, "title": f"{c.title} — {stage}",
                      "work": float(sw.get(stage, 1.0)), **base})
        nodes.append({"id": gid, "kind": "gate", "stage": stage, "of": sid, "after": [sid],
                      "title": f"{c.title} — {stage} approved", "work": float(sw.get("gate", 0.0)), **base})
        prev = [gid]
    return nodes, prev


def _charter_waits(g: _Graph, iid: str, cfg: dict) -> list[str]:
    """Open blockers of an experiment epic whose completion its charter measures: blockers of a kind in config
    `charter_waits_for` (default build), and experiment blockers whose result is required (kind in
    `satisfied_by_done_kinds`). The node is the blocker epic itself, i.e. its final node (after any plan stage)."""
    waits = set(cfg.get("charter_waits_for") or [])
    if not waits:
        return []
    done_kinds = set(cfg.get("satisfied_by_done_kinds") or [])
    return [b for b in g.blockers(iid) if b in g.cands and (g.cands[b].kind in waits or g.cands[b].kind in done_kinds)]


def _nodes_for(g: _Graph, members: list[str], cfg: dict) -> list[dict]:
    """Nodes of one closure (members dependency-first). Epic nodes come `after` their blockers and stage gates."""
    out: list[dict] = []
    for iid in members:
        if iid not in g.cands:  # an already-open gate task blocking a member
            full = g.show(iid)
            out.append({"id": iid, "kind": "gate", "epic": iid, "after": [], "title": full.get("title", iid),
                        "work": float((cfg.get("stage_work") or {}).get("gate", 0.0))})
            continue
        c = g.cands[iid]
        stage_nodes, tail = _stage_nodes(c, cfg, _charter_waits(g, iid, cfg) if c.kind == "experiment" else None)
        out += stage_nodes
        after = list(dict.fromkeys(tail + [b for b in g.blockers(iid)]))
        out.append({"id": iid, "kind": c.kind, "epic": iid, "after": after, "title": c.title, "track": c.track,
                    "roadmap": c.roadmap, "work": c.work, "series": c.series})
    return out


def _counts(node: dict) -> int:
    return 0 if node["kind"] == "gate" else 1


def _toposort(nodes: dict[str, dict], prio: dict[str, int]) -> list[dict]:
    """Dependencies first; among ready nodes the one pulled for the best-ranked seed first."""
    seq = {nid: i for i, nid in enumerate(nodes)}
    left = {nid: {a for a in n["after"] if a in nodes} for nid, n in nodes.items()}
    heap = [(prio[n], seq[n], n) for n, deps in left.items() if not deps]
    heapq.heapify(heap)
    out: list[dict] = []
    while heap:
        _, _, n = heapq.heappop(heap)
        out.append(nodes[n])
        for m, deps in left.items():
            if n in deps:
                deps.discard(n)
                if not deps:
                    heapq.heappush(heap, (prio[m], seq[m], m))
    if len(out) != len(nodes):  # a dependency cycle: cannot happen in beads, but never loop on it
        raise SystemExit("campaign: dependency cycle among " + ", ".join(sorted(set(nodes) - {n['id'] for n in out})))
    return out


def pull(root: Path, cfg: dict, br: Callable[..., Any], now: float, save: bool = True) -> dict | None:
    """Return a draft campaign dict (saved under root unless save=False), or None if nothing can be pulled."""
    exclude = store.excluded_epics(root, retry_parked=bool(cfg.get("retry_parked", False)))
    left_out: dict[str, str] = {}
    cands = ready_candidates(br, cfg, exclude, left_out)
    if not cands:
        return None
    history, alternate = store.history(root), cfg["ranking"].get("alternate_tracks", True)
    by_priority = len(initiatives(cfg)) > 1
    ranked = rank(cands, history, alternate, by_priority)
    carried, past = store.carried_epics(root), estimate.records(root)
    size = cfg["campaign"]
    g = _Graph(br, cfg, exclude)
    chosen: dict[str, dict] = {}     # node id -> node, insertion ordered
    prio: dict[str, int] = {}
    seeds, skipped = [], []
    count, total, hours = 0, 0.0, 0.0
    remaining, picked = list(cands), []
    while remaining:
        # re-ranked after each pick, counting what the draft already holds, so that tracks mix; carry-overs go first
        r = min(rank(remaining, history + picked, alternate, by_priority), key=lambda x: x.cand.id not in carried)
        c, idx = r.cand, len(cands) - len(remaining)
        remaining.remove(c)
        if c.id in carried:
            r.reasons.append("carried over from the last campaign")
        if c.id in chosen:
            continue  # pulled in by a better-ranked seed
        members, bad = g.closure(c.id)
        if bad:
            skipped.append({"epic": c.id, "why": bad})
            continue
        new = [n for n in _nodes_for(g, members, cfg) if n["id"] not in chosen]
        for n in new:
            n["hours"], n["hours_from"] = estimate.estimate(n, past, cfg)
        n_items, n_work = sum(_counts(n) for n in new), sum(n["work"] for n in new)
        n_hours = sum(n["hours"] for n in new)
        if count + n_items > size["max_items"] or (chosen and hours + n_hours > size["target_hours"]):
            skipped.append({"epic": c.id, "why": "campaign size cap"
                            + (f" (closure of {n_items} node(s), {n_hours:g} h, does not fit)" if len(new) > 1 else "")})
            continue
        for n in new:
            chosen[n["id"]] = n
            prio[n["id"]] = idx
        count, total, hours = count + n_items, total + n_work, hours + n_hours
        picked += [{"track": c.track, "work": c.work}]
        seeds.append({"epic": c.id, "pulled_in": [n["id"] for n in new if n["id"] != c.id], "why": r.reasons})
    items = _toposort(chosen, prio)
    cid = store.new_id(root, now)
    camp = {"id": cid, "created": iso(now), "policy": cfg["continuation"]["policy"],
            "budget": cfg["budget"], "items": items, "total_work": round(total, 3), "total_hours": round(hours, 2),
            "hours": {"target": size["target_hours"], "experiment_cap": size["experiment_cap_h"]}}
    if save:
        cdir = Path(root) / cid
        store.save_campaign(cdir, camp)
        store.save_state(cdir, {"status": "draft", "items": {}, "drafted": iso(now)})
        DecisionLog(cdir, now=lambda: now).decision(
            "pull", f"drafted {cid} with {len(items)} node(s) for {len(seeds)} seed(s), about {hours:g} h of {size['target_hours']:g}",
            ("Ranked epics by beads priority, then " if by_priority else "Ranked epics by ") + "phase, track balance, unblock count and work; each seed was pulled with its whole open "
            "dependency closure and the plan/charter stages of every member.",
            candidates=[{"epic": r.cand.id, "kind": r.cand.kind, "key": list(r.key), "why": r.reasons}
                        for r in ranked],
            chosen=[s["epic"] for s in seeds], seeds=seeds, nodes=[n["id"] for n in items], skipped=skipped,
            left_out=left_out,
            would_change_if="a gate closes, beads dependencies change, or the owner pins an item")
    return camp
