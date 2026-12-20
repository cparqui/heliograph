"""Campaign snapshot (frozen, hash-checked) and run state (mutable) on disk.

<campaigns_dir>/<id>/campaign.yaml   frozen at approval: items + policy + budget + approval hash
<campaigns_dir>/<id>/state.json      mutable: status, per-item results, gate id, pid
<campaigns_dir>/<id>/PAUSE|STOP      control files (checked between handler steps)
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import yaml

TERMINAL_ITEM = {"done", "parked", "failed"}


class Busy(RuntimeError):
    pass


def nid(item: dict) -> str:
    """Node id of a campaign item. Campaigns drafted before the subgraph model have no `id`: the epic id is it."""
    return item.get("id") or item["epic"]


def is_epic_node(item: dict) -> bool:
    return not item.get("stage") and item.get("kind") != "gate" and nid(item) == item["epic"]


def items_hash(items: list[dict]) -> str:
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:16]


def list_ids(root: Path) -> list[str]:
    return sorted(p.name for p in Path(root).glob("c-*") if (p / "campaign.yaml").exists())


def new_id(root: Path, now: float) -> str:
    import time
    base = "c-" + time.strftime("%Y%m%d", time.gmtime(now))
    n = 1
    while (Path(root) / f"{base}-{n}").exists():
        n += 1
    return f"{base}-{n}"


def save_campaign(cdir: Path, camp: dict) -> None:
    Path(cdir).mkdir(parents=True, exist_ok=True)
    (Path(cdir) / "campaign.yaml").write_text(yaml.safe_dump(camp, sort_keys=False))


def load_campaign(cdir: Path) -> dict:
    return yaml.safe_load((Path(cdir) / "campaign.yaml").read_text())


def load_state(cdir: Path) -> dict:
    p = Path(cdir) / "state.json"
    return json.loads(p.read_text()) if p.exists() else {"status": "draft", "items": {}}


def save_state(cdir: Path, st: dict) -> None:
    tmp = Path(cdir) / "state.json.tmp"
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True))
    os.replace(tmp, Path(cdir) / "state.json")


def is_approved(camp: dict) -> bool:
    ap = camp.get("approved")
    return bool(ap) and ap.get("hash") == items_hash(camp["items"])


def approve(cdir: Path, by: str, at: str) -> dict:
    camp = load_campaign(cdir)
    camp["approved"] = {"by": by, "at": at, "hash": items_hash(camp["items"])}
    save_campaign(cdir, camp)
    st = load_state(cdir)
    if st["status"] == "draft":
        st["status"] = "approved"
    save_state(cdir, st)
    return camp


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@contextmanager
def lock(path: Path) -> Iterator[None]:
    """Non-blocking exclusive flock; raises Busy if someone else holds it."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise Busy(str(path)) from e
        yield
    finally:
        f.close()


def control(cdir: Path) -> str | None:
    d = Path(cdir)
    if (d / "STOP").exists():
        return "stopped"
    if (d / "PAUSE").exists():
        return "paused"
    return None


def awaiting_human(st: dict) -> bool:
    return (st.get("halted") or {}).get("reason") == "awaiting human"


def active_item_ids(root: Path) -> set[str]:
    """Epics already in a campaign that has not finished: they must not be pulled again."""
    out: set[str] = set()
    for cid in list_ids(root):
        st = load_state(Path(root) / cid)
        if st["status"] in ("done", "rejected") or (st["status"] == "halted" and not awaiting_human(st)):
            continue
        out |= {i["epic"] for i in load_campaign(Path(root) / cid)["items"]}
    return out


def excluded_epics(root: Path, retry_parked: bool = False) -> set[str]:
    """Epics that must not be pulled: in an unfinished campaign, already done, or parked/failed (unless retrying).

    A done build epic stays open in beads while it waits at its gate, so open != pullable.
    """
    out = active_item_ids(root)
    skip = {"done"} if retry_parked else {"done", "parked", "failed"}
    for cid in list_ids(root):
        cdir = Path(root) / cid
        for epic, rec in load_state(cdir)["items"].items():
            if rec.get("status") in skip:
                out.add(epic)
    return out


def history(root: Path, work_of_epic: dict[str, float] | None = None) -> list[dict]:
    """Completed items across campaigns: [{track, work, epic}] for alternation by work share."""
    out: list[dict[str, Any]] = []
    for cid in list_ids(root):
        cdir = Path(root) / cid
        camp, st = load_campaign(cdir), load_state(cdir)
        for it in camp["items"]:
            if is_epic_node(it) and st["items"].get(nid(it), {}).get("status") == "done":
                out.append({"epic": it["epic"], "track": it.get("track"), "work": it.get("work", 1.0)})
    return out
