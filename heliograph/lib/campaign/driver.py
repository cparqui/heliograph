"""Run one approved campaign: each item's handler in order, results recorded to beads and the log."""
from __future__ import annotations

import time
import traceback
from pathlib import Path
from typing import Any, Callable

from . import store
from .decisions import DecisionLog, iso
from .types import Ctx, Result


def _comment(br: Callable[..., Any], epic: str, actor: str, text: str) -> None:
    try:
        br("comments", "add", epic, "--actor", actor, "--message", text, json=False)
    except Exception:  # noqa: BLE001 - a failed comment must not stop the campaign
        pass


def run_campaign(cdir: Path, meta_repo: Path, cfg: dict, br: Callable[..., Any],
                 registry: dict[str, Callable], now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] | None = None, dry_run: bool = False) -> dict:
    cdir = Path(cdir)
    if dry_run:  # a dry run must leave the real campaign's state, log and comments untouched: run on a copy
        import shutil
        import tempfile
        scratch = Path(tempfile.mkdtemp(prefix="campaign-dry-")) / cdir.name
        shutil.copytree(cdir, scratch, ignore=shutil.ignore_patterns(".lock", "PAUSE", "STOP"))
        cdir = scratch
    camp = store.load_campaign(cdir)
    if not store.is_approved(camp):
        raise SystemExit(f"{camp['id']}: not approved, or items changed since approval (hash mismatch)")
    log = DecisionLog(cdir, now=now)
    actor = cfg.get("actor", "campaign")
    with store.lock(cdir / ".lock"):
        st = store.load_state(cdir)
        st["status"], st["pid"] = "running", __import__("os").getpid()
        st.setdefault("started", iso(now()))
        store.save_state(cdir, st)
        t0, fails = now(), 0
        halted: str | None = None
        for item in camp["items"]:
            epic = item["epic"]
            rec = st["items"].get(epic, {})
            if rec.get("status") in store.TERMINAL_ITEM:
                continue
            ctl = store.control(cdir)
            if ctl or (now() - t0) / 3600 > cfg["max_wall_h"]:
                halted = ctl or "wall-clock cap reached"
                break
            handler = registry.get(item.get("kind") or "")
            if handler is None:
                res = Result("parked", f"no handler for kind {item.get('kind')!r}",
                             reason=f"no handler registered for kind {item.get('kind')!r}")
            else:
                ctx = Ctx(meta_repo=Path(meta_repo), campaign_id=camp["id"], campaign_dir=cdir,
                          budget={**cfg["budget"], **(camp.get("budget") or {}), "series": item.get("series")},
                          dry_run=dry_run, br=br, log=log.event, sleep=sleep, now=now)
                st["items"][epic] = {"status": "in_progress", "started": iso(now())}
                store.save_state(cdir, st)
                try:
                    res = handler(epic, ctx)
                except Exception as exc:  # noqa: BLE001
                    res = Result("failed", f"handler crashed: {exc}", reason=traceback.format_exc(limit=3))
            st["items"][epic] = {"status": res.status, "summary": res.summary, "reason": res.reason,
                                 "artifacts": res.artifacts, "cost": res.cost, "finished": iso(now())}
            store.save_state(cdir, st)
            log.decision("item_" + res.status, f"{epic} ({item.get('roadmap') or item.get('kind')}): {res.summary}",
                         res.reason or "", evidence=res.artifacts)
            if not dry_run:
                _comment(br, epic, actor, f"campaign {camp['id']}: {res.status}. {res.summary}"
                         + (f" Reason: {res.reason}" if res.reason else ""))
            fails = fails + 1 if res.status == "failed" else 0
            if fails >= cfg["max_consecutive_failures"]:
                halted = f"{fails} failures in a row"
                break
        pending = [i for i in camp["items"] if st["items"].get(i["epic"], {}).get("status") not in store.TERMINAL_ITEM]
        if halted:
            st["status"] = "paused" if halted in ("paused",) else "halted"
            st["halted"] = {"reason": halted, "at": iso(now())}
            log.decision("halt", f"campaign {camp['id']} stopped: {halted}", "")
        elif not pending:
            st["status"], st["finished"] = "done", iso(now())
            log.decision("finish", f"campaign {camp['id']} finished", "")
        st["pid"] = None
        store.save_state(cdir, st)
        return st
