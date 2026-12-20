"""Run one approved campaign: each item's handler in order, results recorded to beads and the log."""
from __future__ import annotations

import time
import traceback
from pathlib import Path
from typing import Any, Callable

from . import store
from .decisions import DecisionLog, iso
from .types import Ctx, Result
from usage import UsageGate, UsageHalt, UsageInterrupted


def _comment(br: Callable[..., Any], epic: str, actor: str, text: str) -> None:
    try:
        br("comments", "add", epic, "--actor", actor, "--message", text, json=False)
    except Exception:  # noqa: BLE001 - a failed comment must not stop the campaign
        pass


def run_campaign(cdir: Path, meta_repo: Path, cfg: dict, br: Callable[..., Any],
                 registry: dict[str, Callable], now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] | None = None, dry_run: bool = False,
                 probe: Callable[[], dict] | None = None) -> dict:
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
        gate = None if dry_run else UsageGate(cdir / "usage.json", cfg.get("usage"), probe=probe, now=now,
                                              sleep=sleep or time.sleep, log=log.event)
        usage_gate = (lambda: gate.wait_for_room(lambda: store.control(cdir))) if gate else None
        halted: str | None = None
        retry_halt = False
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
                          dry_run=dry_run, br=br, log=log.event, sleep=sleep, now=now,
                          usage_gate=usage_gate)
                budget_call_guard = (cfg.get("usage") or {}).get("call_guard_usd")
                if budget_call_guard is not None:
                    ctx.budget.setdefault("call_guard_usd", budget_call_guard)
                st["items"][epic] = {"status": "in_progress", "started": iso(now())}
                store.save_state(cdir, st)
                try:
                    if usage_gate:
                        usage_gate()
                    res = handler(epic, ctx)
                except UsageHalt as exc:
                    res = Result("parked", f"usage ceiling: {exc}", reason=f"usage ceiling: {exc}", retry=True)
                except UsageInterrupted as exc:
                    res = Result("parked", exc.reason, reason=exc.reason, retry=True)
                except Exception as exc:  # noqa: BLE001
                    res = Result("failed", f"handler crashed: {exc}", reason=traceback.format_exc(limit=3))
            status = "paused" if res.retry and res.status == "parked" else res.status
            st["items"][epic] = {"status": status, "summary": res.summary, "reason": res.reason,
                                 "artifacts": res.artifacts, "cost": res.cost, "finished": iso(now())}
            store.save_state(cdir, st)
            log.decision("item_" + res.status, f"{epic} ({item.get('roadmap') or item.get('kind')}): {res.summary}",
                         res.reason or "", evidence=res.artifacts)
            if not dry_run:
                _comment(br, epic, actor, f"campaign {camp['id']}: {res.status}. {res.summary}"
                         + (f" Reason: {res.reason}" if res.reason else ""))
            if status == "paused":
                halted, retry_halt = res.reason or "paused", True
                break
            fails = fails + 1 if res.status == "failed" else 0
            if fails >= cfg["max_consecutive_failures"]:
                halted = f"{fails} failures in a row"
                break
        pending = [i for i in camp["items"] if st["items"].get(i["epic"], {}).get("status") not in store.TERMINAL_ITEM]
        if halted:
            st["status"] = "paused" if retry_halt or halted == "paused" else "halted"
            st["halted"] = {"reason": halted, "at": iso(now())}
            log.decision("halt", f"campaign {camp['id']} stopped: {halted}", "")
        elif not pending:
            st["status"], st["finished"] = "done", iso(now())
            log.decision("finish", f"campaign {camp['id']} finished", "")
        st["pid"] = None
        store.save_state(cdir, st)
        return st
