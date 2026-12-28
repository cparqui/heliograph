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

TERMINAL_ITEM = {"done", "dropped", "resolved", "carried"}   # finished in this campaign (carried: pulled again)
STOPPED_ITEM = {"parked", "failed"}               # stopped, not terminal: the owner can resume them in the running campaign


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


def unreadable(cdir: Path) -> str | None:
    """Why this campaign's files cannot be used (empty or half written, an item without an id); None when they can."""
    try:
        for i in load_campaign(cdir)["items"]:
            nid(i)
        if not isinstance(load_state(cdir)["items"], dict):
            return "state.json: items is not a mapping"
    except Exception as e:  # noqa: BLE001 - whatever is wrong with the file
        return f"{type(e).__name__}: {str(e)[:200]}"
    return None


def readable_ids(root: Path) -> list[str]:
    """`list_ids` without the campaigns that cannot be read, so that one of them does not hide everything else."""
    return [c for c in list_ids(root) if not unreadable(Path(root) / c)]


def new_id(root: Path, now: float) -> str:
    import time
    base = "c-" + time.strftime("%Y%m%d", time.gmtime(now))
    n = 1
    while (Path(root) / f"{base}-{n}").exists():
        n += 1
    return f"{base}-{n}"


def save_campaign(cdir: Path, camp: dict) -> None:
    Path(cdir).mkdir(parents=True, exist_ok=True)
    tmp = Path(cdir) / "campaign.yaml.tmp"
    tmp.write_text(yaml.safe_dump(camp, sort_keys=False))
    os.replace(tmp, Path(cdir) / "campaign.yaml")


def load_campaign(cdir: Path) -> dict:
    return yaml.safe_load((Path(cdir) / "campaign.yaml").read_text())


def load_state(cdir: Path) -> dict:
    p = Path(cdir) / "state.json"
    return json.loads(p.read_text()) if p.exists() else {"status": "draft", "items": {}}


def save_state(cdir: Path, st: dict) -> None:
    tmp = Path(cdir) / "state.json.tmp"
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True))
    os.replace(tmp, Path(cdir) / "state.json")


def chain_ok(camp: dict) -> bool:
    """The approved items are an unchanged prefix of `items` and every extension is a hashed append to it.

    campaign.yaml: `approved.hash` covers the items as first approved; each `extensions[]` entry records the hash of
    everything before it (`prefix_hash`), the node ids it appended (`added`) and the hash after (`hash`).
    """
    ap, items = camp.get("approved"), camp["items"]
    exts = camp.get("extensions") or []
    n = len(items) - sum(len(e.get("added") or []) for e in exts)
    if not ap or n < 0 or ap.get("hash") != items_hash(items[:n]):
        return False
    prev = ap["hash"]
    for e in exts:
        added = e.get("added") or []
        if e.get("prefix_hash") != prev or [nid(i) for i in items[n:n + len(added)]] != added:
            return False
        n += len(added)
        prev = items_hash(items[:n])
        if e.get("hash") != prev:
            return False
    return True


def is_approved(camp: dict) -> bool:
    return bool(camp.get("approved")) and chain_ok(camp)


def extend_campaign(cdir: Path, camp: dict, new_nodes: list[dict], gate: str, at: str) -> dict:
    """Append `new_nodes` to an approved campaign, authorised by `gate`, and extend the hash chain.

    Append-only: existing items are never touched, so the approved prefix hash still verifies. `camp["items"]` is
    extended in place (the running driver shares that list) and campaign.yaml is rewritten atomically.
    """
    if not is_approved(camp):
        raise ValueError(f"{camp.get('id')}: refusing to extend a campaign whose approved hash chain does not verify")
    entry = {"gate": gate, "at": at, "prefix_hash": items_hash(camp["items"]), "added": [nid(n) for n in new_nodes]}
    camp["items"].extend(new_nodes)
    entry["hash"] = items_hash(camp["items"])
    camp.setdefault("extensions", []).append(entry)
    camp["total_work"] = round(sum(float(i.get("work", 0.0)) for i in camp["items"]), 3)
    save_campaign(cdir, camp)
    return entry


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
        if (Path(root) / cid / "STOP").exists() and not (st["status"] == "running" and pid_alive(st.get("pid"))):
            continue    # stopped, also when an older runner recorded it as paused
        out |= {i["epic"] for i in load_campaign(Path(root) / cid)["items"]}
    return out


def excluded_epics(root: Path, retry_parked: bool = False) -> set[str]:
    """Epics that must not be pulled: in an unfinished campaign, already done, or parked/failed (unless retrying).

    A done build epic stays open in beads while it waits at its gate, so open != pullable.
    """
    out = active_item_ids(root)
    skip = {"done", "dropped", "resolved"} | (set() if retry_parked else STOPPED_ITEM)
    from .outcome import reopened
    again = reopened(root)
    for cid in list_ids(root):
        cdir = Path(root) / cid
        for epic, rec in load_state(cdir)["items"].items():
            if rec.get("status") in skip and cid not in again.get(epic.split("#")[0], []):
                out.add(epic)
    return out


def carried_epics(root: Path) -> set[str]:
    """Epics whose latest record is `carried`: stopped at the per-experiment cap, to be continued."""
    last: dict[str, str] = {}
    for cid in sorted(list_ids(root), key=lambda c: (c.rsplit("-", 1)[0], int(c.rsplit("-", 1)[1]))):
        for node, rec in load_state(Path(root) / cid)["items"].items():
            if "#" not in node:
                last[node] = rec.get("status")
    return {e for e, s in last.items() if s in ("carried", "paused")}


def stop(cdir: Path, at: str) -> None:
    """Write STOP. With no live runner, or one only waiting, mark the campaign stopped now, so that its unfinished
    items can be pulled at once. A runner inside a step marks it itself when the step ends."""
    cdir = Path(cdir)
    (cdir / "STOP").write_text(at)
    st = load_state(cdir)
    finished = st["status"] in ("done", "rejected")
    if not finished and (st["status"] != "running" or not pid_alive(st.get("pid"))):
        st["status"], st["halted"] = "halted", {"reason": "stopped", "at": at}
        save_state(cdir, st)


def unstop(cdir: Path) -> None:
    st = load_state(cdir)
    if st["status"] == "halted" and (st.get("halted") or {}).get("reason") == "stopped":
        st["status"] = "approved" if (load_campaign(cdir).get("approved")) else "draft"
        st.pop("halted")
        save_state(cdir, st)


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
