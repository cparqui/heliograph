"""Hours per campaign item, from the run times recorded by earlier campaigns."""
from __future__ import annotations

from pathlib import Path

from . import store

SERIES_PER_EXPERIMENT = 2   # the loop's minimum (experiment/loop.py DEFAULT_SERIES)


def records(root: Path) -> list[dict]:
    """[{kind, series, hours, n}] of items that ran to their end (or to the per-experiment cap). `n`: series run."""
    out = []
    for cid in store.list_ids(root):
        cdir = Path(root) / cid
        items = store.load_state(cdir)["items"]
        for it in store.load_campaign(cdir)["items"]:
            rec = items.get(store.nid(it)) or {}
            cost = rec.get("cost") or {}
            hours = rec.get("hours") or float(cost.get("wall_s") or 0) / 3600  # wall_s: campaigns before `hours`
            if rec.get("status") not in ("done", "carried") or it.get("kind") == "gate" or hours <= 0:
                continue
            out.append({"kind": it.get("kind"), "series": it.get("series"), "hours": float(hours),
                        "n": int(cost.get("series_run") or cost.get("series") or 1), "status": rec["status"]})
    return out


def estimate(node: dict, past: list[dict], cfg: dict) -> tuple[float, str]:
    """(hours, where it came from): the same series' record, else the same kind's, else the stated default.
    An experiment is (hours per series) x (series still due, at least one), limited to the per-experiment cap."""
    kind, series = node["kind"], node.get("series")
    if kind == "gate":
        return 0.0, "gate"
    size = cfg["campaign"]
    same = [r for r in past if r["kind"] == kind and series and r["series"] == series]
    used, source = (same, "same series") if same else ([r for r in past if r["kind"] == kind], "same kind")
    due = SERIES_PER_EXPERIMENT
    if kind == "experiment" and same and same[-1]["status"] == "carried":
        due = max(1, due - sum(r["n"] for r in same))
    if not used:
        hours, source = float((size.get("default_hours") or {}).get(kind, 1.0)), "default"
        hours *= due / SERIES_PER_EXPERIMENT if kind == "experiment" else 1
    elif kind == "experiment":
        hours = sum(r["hours"] for r in used) / sum(r["n"] for r in used) * due
    else:
        hours = sum(r["hours"] for r in used) / len(used)
    if kind == "experiment":
        hours = min(hours, float(size["experiment_cap_h"]))
    return round(hours, 2), source
