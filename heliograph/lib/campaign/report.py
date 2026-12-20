"""Periodic digest: what finished, what is parked, decisions made, what is next."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import store
from .decisions import DecisionLog, iso


def todo_top(root: Path, meta: Path, cfg: dict, br, gh=None, k: int = 3) -> str:
    """Top-k owner to-do items as text ("" when nothing waits or the lookup fails)."""
    from . import guide
    try:
        items = guide.collect(root, meta, br, gh, cfg["continuation"]["gate_assignee"], None, cfg["retry_parked"])
    except Exception:  # noqa: BLE001 - a digest must still go out
        return ""
    return guide.top(items, k) if items else ""


def build_digest(root: Path, since: float, now: float, br=None, todo: str = "") -> str:
    cut = iso(since)
    lines = [f"# Campaign digest {iso(now)}", f"_Covering {cut} to {iso(now)}_", ""]
    if todo:
        lines += ["## Waiting on you (top 3; full steps: `campaign todo`)", todo, ""]
    done, parked, running, drafts, drift = [], [], [], [], []
    decisions: list[str] = []
    for cid in store.list_ids(root):
        cdir = Path(root) / cid
        camp, st = store.load_campaign(cdir), store.load_state(cdir)
        for it in camp["items"]:
            rec = st["items"].get(it["epic"], {})
            when = rec.get("finished", "")
            row = f"- {it['epic']} ({it.get('roadmap') or it.get('kind')}) in {cid}: {rec.get('summary', '')}"
            if rec.get("status") == "done" and when >= cut:
                done.append(row)
            elif rec.get("status") in ("parked", "failed") and when >= cut:
                parked.append(row + f" **{rec['status']}**: {rec.get('reason') or ''}")
            if br is not None and rec.get("status") == "done":
                try:
                    cur = br("show", it["epic"])
                    cur = cur[0] if isinstance(cur, list) else cur
                    if cur.get("status") == "open":
                        drift.append(f"- {it['epic']} is open in beads but done in {cid}")
                except Exception:  # noqa: BLE001
                    pass
        if st["status"] == "running":
            running.append(f"- {cid}: {sum(1 for v in st['items'].values() if v.get('status') in store.TERMINAL_ITEM)}"
                           f"/{len(camp['items'])} items finished")
        if st["status"] == "draft":
            drafts.append(f"- {cid}: " + ", ".join(i["epic"] for i in camp["items"])
                          + f"\n  approve: `campaign approve {cid}`" + (f" or close gate {st['gate_id']}" if st.get("gate_id") else ""))
        for e in DecisionLog(cdir).entries(since):
            if e["type"] == "decision" and e["kind"] not in ("item_done", "item_parked", "item_failed"):
                decisions.append(f"- {e['at']} {cid} {e['kind']}: {e['summary']}")
    for title, rows in (("Finished", done), ("Parked or failed (needs you)", parked), ("Running now", running),
                        ("Decisions", decisions), ("Draft next campaign (waiting for approval)", drafts),
                        ("Drift from beads", drift)):
        lines += [f"## {title}", *(rows or ["- none"]), ""]
    return "\n".join(lines)


def write_digest(root: Path, text: str, now: float) -> Path:
    d = Path(root) / "digests"
    d.mkdir(parents=True, exist_ok=True)
    p = d / (time.strftime("%Y-%m-%d-%H%M", time.gmtime(now)) + ".md")
    p.write_text(text)
    return p


def notify(cmd: str | None, path: Path, text: str) -> None:
    """Run the configured notify command: digest path as $1, the summary on stdin."""
    if not cmd:
        return
    subprocess.run(["bash", "-c", cmd, "campaign-notify", str(path)], input=text[:3500], text=True, timeout=60, check=False)


def due(tick: dict, cfg: dict, now: float) -> bool:
    last = tick.get("last_report")
    return last is None or now - float(last) >= float(cfg["report"]["every_h"]) * 3600
