"""Epic metadata the campaign cares about: labels plus an optional fenced ```campaign``` YAML block."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import yaml

_BLOCK = re.compile(r"```campaign\s*\n(.*?)```", re.S)


def label(labels: list[str], prefix: str) -> str | None:
    for lb in labels or []:
        if lb.startswith(prefix):
            return lb[len(prefix):]
    return None


def parse_block(description: str | None) -> dict[str, Any]:
    m = _BLOCK.search(description or "")
    if not m:
        return {}
    data = yaml.safe_load(m.group(1))
    return data if isinstance(data, dict) else {}


def branching(description: str | None) -> tuple[str | None, bool]:
    """(base branch, feature mode) from the ```campaign block's `base:` and `mode: feature`.

    `base` is what dispatch.sh cuts `epic/<id>` from (None: the default, main). In feature mode the integrator
    merges `epic/<id>` into `base` with no PR and no gate, so `base` must not be the main line.
    Raises ValueError on a setting that cannot be honoured; an unparsable block that sets neither is ignored."""
    try:
        block = parse_block(description)
    except yaml.YAMLError as exc:
        m = _BLOCK.search(description or "")
        if m and re.search(r"(^|[{,])\s*(base|mode)\s*:", m.group(1), re.M):
            raise ValueError(f"unparsable campaign block: {exc}") from exc
        return None, False
    base, mode = block.get("base"), block.get("mode")
    if base is not None and (not isinstance(base, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]*", base)
                             or base.startswith(("refs/", "origin/")) or base == "HEAD"):
        raise ValueError(f"campaign `base:` must be a plain branch name, got {base!r}")
    if mode is None:
        return base, False
    if mode != "feature":
        raise ValueError(f"unknown campaign `mode: {mode}` (only `feature`)")
    if base is None or base in ("main", "master"):
        raise ValueError("campaign `mode: feature` needs a `base:` feature branch other than main/master")
    return base, True


def work_of(cost: dict | None, weights: dict) -> tuple[float, bool]:
    """Weighted work estimate and whether it came from a real estimate."""
    if not cost:
        return float(weights.get("default", 1.0)), False
    total = sum(float(v) * float(weights.get(k, 0.0)) for k, v in cost.items() if isinstance(v, (int, float)))
    return (total, True) if total > 0 else (float(weights.get("default", 1.0)), False)


@dataclass
class Candidate:
    id: str
    title: str
    kind: str | None
    track: str | None
    rphase: int
    roadmap: str | None
    work: float
    estimated: bool
    unblocks: int
    labels: list[str] = field(default_factory=list)
    series: str | None = None
    priority: int = 2  # beads priority, 0 = most urgent


def candidate(issue: dict, weights: dict) -> Candidate:
    labels = list(issue.get("labels") or [])
    block = parse_block(issue.get("description"))
    work, est = work_of(block.get("cost"), weights)
    rp = label(labels, "rphase:")
    try:
        rphase = int(rp) if rp is not None else 99
    except ValueError:
        rphase = 99
    return Candidate(
        id=issue["id"], title=issue.get("title", ""), kind=label(labels, "kind:"),
        track=label(labels, "track:"), rphase=rphase, roadmap=label(labels, "roadmap:"),
        work=work, estimated=est, unblocks=int(issue.get("_unblocks", issue.get("dependent_count") or 0)),
        labels=labels, series=block.get("series"),
        priority=int(2 if issue.get("priority") is None else issue["priority"]),
    )
