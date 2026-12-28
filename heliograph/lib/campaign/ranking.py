"""Pure ranking of candidate epics for the next campaign.

Order: lowest open roadmap phase first (stage clearing); within a phase prefer the track that has
had less completed work (alternation by cumulative work share), then more epics unblocked, then
cheaper work, then id for determinism. A pull across several initiatives puts beads priority (P0 first)
ahead of all of these, since roadmap phases of different initiatives do not compare.
"""
from __future__ import annotations

from dataclasses import dataclass

from .epic import Candidate


@dataclass
class Ranked:
    cand: Candidate
    key: tuple
    reasons: list[str]


def track_work(history: list[dict]) -> dict[str, float]:
    """history: [{"track": "A", "work": 3.0}, ...] for epics already completed."""
    out: dict[str, float] = {}
    for h in history:
        if h.get("track"):
            out[h["track"]] = out.get(h["track"], 0.0) + float(h.get("work") or 0.0)
    return out


def rank(cands: list[Candidate], history: list[dict], alternate: bool = True,
         by_priority: bool = False) -> list[Ranked]:
    done = track_work(history)
    tracks = {c.track for c in cands if c.track}
    behind = None
    if alternate and len(tracks | set(done)) > 1:
        behind = min(sorted(tracks | set(done)), key=lambda t: done.get(t, 0.0))
    out = []
    for c in cands:
        penalty = 0 if (behind is None or c.track in (None, behind)) else 1
        why = [f"phase {c.rphase}" if c.rphase != 99 else "no phase label",
               f"unblocks {c.unblocks}", f"work {c.work:g}{'' if c.estimated else ' (default, no estimate)'}"]
        if behind and c.track:
            why.append(f"track {c.track} {'is behind' if penalty == 0 else 'is ahead'} on completed work")
        key = (c.rphase, penalty, -c.unblocks, c.work, c.id)
        if by_priority:
            key, why = (c.priority, *key), [f"priority P{c.priority}", *why]
        out.append(Ranked(c, key, why))
    return sorted(out, key=lambda r: r.key)
