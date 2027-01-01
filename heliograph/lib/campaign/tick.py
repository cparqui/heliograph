"""`campaign tick`: one idempotent step, safe to run from cron every few minutes.

1. a running campaign (live pid) -> nothing to start
2. an approved, unfinished campaign -> start its runner detached
3. otherwise, if idle: ensure a draft exists (pull), then ask the continuation policy
4. if a report is due, write the digest and notify
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from . import config, policies, report, store
from .decisions import DecisionLog, iso
from .pull import pull


def spawn_runner(cdir: Path) -> int:
    """Start `python -m campaign run <id>` detached; its output goes to <cdir>/run.log."""
    log = open(cdir / "run.log", "a")
    p = subprocess.Popen([sys.executable, "-m", "campaign", "run", cdir.name], stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True, cwd=str(cdir.parent.parent),
                         env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
    return p.pid


def _tick_state(root: Path) -> dict:
    p = Path(root) / "tick.json"
    return json.loads(p.read_text()) if p.exists() else {}


def tick(meta_repo: Path, cfg: dict, br: Callable[..., Any], now: float,
         spawn: Callable[[Path], int] = spawn_runner) -> list[str]:
    root = config.campaigns_root(meta_repo, cfg)
    root.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    with store.lock(root / ".tick.lock"):
        ids = store.list_ids(root)
        states = {cid: store.load_state(root / cid) for cid in ids}
        running = [c for c, s in states.items() if s["status"] in ("running", "waiting") and store.pid_alive(s.get("pid"))]
        if running:
            notes.append(f"running: {running[0]}")
        else:
            for cid, st in states.items():  # a crashed runner leaves status=running with a dead pid
                if st["status"] in ("running", "waiting"):
                    st["status"] = "approved"
                    store.save_state(root / cid, st)
                    states[cid] = st
            from .guide import approve_merged_gates
            closed: list = []
            notes += [f"gate {g['id']} {why}" for g, why in approve_merged_gates(
                br, (cfg.get("budget") or {}).get("gh"), meta=meta_repo, closed=closed)]
            notes += [f"closed {epic}: gate {g['id']} is merged" for g, epic in closed]
            resumable = [c for c, s in states.items()
                         if (s["status"] in ("approved", "paused") or _gate_answered(s, br)
                             or _item_answered(s, store.load_campaign(root / c), br, cfg)) and store.is_approved(store.load_campaign(root / c))
                         and not store.control(root / c)]
            if resumable:
                pid = spawn(root / resumable[0])
                notes.append(f"started runner for {resumable[0]} (pid {pid})")
            else:
                notes += _idle(root, cfg, br, now, states, spawn)
        ts = _tick_state(root)
        if report.due(ts, cfg, now):
            text = report.build_digest(root, ts.get("last_report") or now - 86400, now, br,
                                       todo=report.todo_top(root, meta_repo, cfg, br))
            path = report.write_digest(root, text, now)
            report.notify(cfg["report"].get("notify_cmd"), path, text)
            ts["last_report"] = now
            (root / "tick.json").write_text(json.dumps(ts))
            notes.append(f"digest written: {path}")
    return notes


def _gate_answered(st: dict, br: Callable[..., Any]) -> bool:
    """A campaign that ended `halted: awaiting human` restarts once one of its awaited gates is no longer open."""
    if st["status"] != "halted" or not store.awaiting_human(st):
        return False
    for e in st.get("awaited") or []:
        try:
            g = br("show", e["gate"]) if e.get("gate") else None
            g = (g[0] if isinstance(g, list) else g) or {}
            if g.get("status") == "closed":
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _item_answered(st: dict, camp: dict, br: Callable[..., Any], cfg: dict) -> bool:
    """Ended `halted: awaiting human` with a stopped item (e.g. a question) the owner has since acted on."""
    if st["status"] != "halted" or not store.awaiting_human(st):
        return False
    from .driver import owner_marker
    for n in camp["items"]:
        rec = st["items"].get(store.nid(n)) or {}
        if rec.get("status") in store.STOPPED_ITEM and owner_marker(br, cfg.get("actor", "campaign"), n["epic"], rec):
            return True
    return False


def _idle(root, cfg, br, now, states, spawn) -> list[str]:
    drafts = [c for c, s in states.items() if s["status"] == "draft"]
    if not drafts:
        camp = pull(root, cfg, br, now)
        if camp is None:
            return ["idle: nothing ready to pull"]
        drafts = [camp["id"]]
    cid = drafts[0]
    cdir = root / cid
    started_today = sum(1 for c in states if c.startswith("c-" + iso(now)[:10].replace("-", "")))
    log = DecisionLog(cdir, now=lambda: now)
    env = policies.Env(root=root, cdir=cdir, cfg=cfg, br=br, now=now, started_today=started_today, log=log)
    d = policies.get(cfg["continuation"]["policy"]).evaluate(env)
    if d.action == "start":
        store.approve(cdir, by=f"policy:{cfg['continuation']['policy']}", at=iso(now))
        log.decision("approve", f"{cid} approved by {cfg['continuation']['policy']} policy", d.reason)
        return [f"approved {cid}: {d.reason}", f"started runner (pid {spawn(cdir)})"]
    if d.action == "reject":
        st = store.load_state(cdir)
        st["status"] = "rejected"
        store.save_state(cdir, st)
        log.decision("reject", f"{cid} rejected", d.reason)
        return [f"rejected {cid}: {d.reason}"]
    return [f"waiting on {cid}: {d.reason}"]
