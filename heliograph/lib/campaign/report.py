"""Periodic digest: what finished, what is parked, decisions made, what is next."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import store
from .decisions import DecisionLog, iso


def gate_action(gate: str, label: str, owner: str = "tai") -> str:
    """The exact thing a human does to answer a gate."""
    approve = f'br close {gate} --reason "approved: <note>" --actor {owner}'
    revise = f'br comments add {gate} --message "revise: <what to change>" --actor {owner}'
    if label == "build-to-deploy":
        return f"merge the PR on GitHub, then `{approve}`; or request changes with `{revise}`"
    return f"`{approve}`; or request changes with `{revise}`"


def render_awaiting(awaited: list[dict], owner: str = "tai") -> str:
    """Every awaited gate with the exact human action and every node it unblocks (a pure function: golden-tested)."""
    if not awaited:
        return "Nothing is awaited."
    lines = []
    for n, e in enumerate(awaited, 1):
        unblocks = ", ".join(e.get("unblocks") or []) or "nothing yet"
        if e.get("gate"):
            lines += [f"{n}. gate {e['gate']} ({e.get('label') or 'gate'}) holds {e['node']}",
                      f"   do: {gate_action(e['gate'], e.get('label') or '', owner)}"]
        else:
            lines += [f"{n}. epic {e['epic']} is not closed yet",
                      f"   do: merge its work, then `br close {e['epic']} --reason \"merged\" --actor {owner}`"]
        lines.append(f"   unblocks: {unblocks}")
    return "\n".join(lines)


def render_waiting_plain(awaited: list[dict], br) -> str:
    """The notification: what is waiting for the owner, in words, with no beads ids."""
    from channels.view import HOW_TO_ANSWER, gate_kind
    from .guide import Beads, _epic_of, gate_title
    beads = Beads(br)
    lines = ["Waiting for you (other work goes on):"]
    for n, e in enumerate(awaited, 1):
        g = beads.lookup(e["gate"]) or {"id": e["gate"]}
        lines.append(f"{n}. {gate_title(g, e.get('epic') or _epic_of(g), beads)}\n   {HOW_TO_ANSWER[gate_kind(g)]}")
    return "\n".join(lines) + "\n/todo shows each one with its buttons."


def todo_top(root: Path, meta: Path, cfg: dict, br, gh=None, k: int = 3) -> str:
    """Top-k owner to-do items as text ("" when nothing waits or the lookup fails)."""
    from . import guide
    try:
        items = guide.collect(root, meta, br, gh, cfg["continuation"]["gate_assignee"], None, cfg["retry_parked"],
                             initiatives=guide.scope_initiatives(meta, cfg))
    except Exception:  # noqa: BLE001 - a digest must still go out
        return ""
    items = [i for i in items if i.kind != "parked" or i.extra.get("current")]   # earlier campaigns: /parked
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
            nid = store.nid(it)
            rec = st["items"].get(nid, {})
            when = rec.get("finished", "")
            row = f"- {nid} ({it.get('roadmap') or it.get('kind')}) in {cid}: {rec.get('summary', '')}"
            if rec.get("status") == "done" and when >= cut:
                done.append(row)
            elif rec.get("status") in ("parked", "failed") and when >= cut:
                parked.append(row + f" **{rec['status']}**: {rec.get('reason') or ''}")
            if br is not None and rec.get("status") == "done" and store.is_epic_node(it) and it["kind"] != "gate":
                try:
                    cur = br("show", it["epic"])
                    cur = cur[0] if isinstance(cur, list) else cur
                    if cur.get("status") == "open":
                        drift.append(f"- {it['epic']} is open in beads but done in {cid}")
                except Exception:  # noqa: BLE001
                    pass
        if st["status"] in ("running", "waiting"):
            running.append(f"- {cid} ({st['status']}): {sum(1 for v in st['items'].values() if v.get('status') in store.TERMINAL_ITEM)}"
                           f"/{len(camp['items'])} items finished")
            if st.get("awaited"):
                running.append("  awaiting:\n" + "\n".join("  " + x for x in render_awaiting(st["awaited"]).splitlines()))
        if st["status"] == "draft":
            drafts.append(f"- {cid}: " + ", ".join(store.nid(i) for i in camp["items"])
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
