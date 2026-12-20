"""Run one approved campaign: each item's handler in order, results recorded to beads and the log."""
from __future__ import annotations

import time
import traceback
from pathlib import Path
from typing import Any, Callable

from . import report, store
from .decisions import DecisionLog, iso
from .types import Ctx, Result
from usage import UsageGate, UsageHalt, UsageInterrupted


def _comment(br: Callable[..., Any], epic: str, actor: str, text: str) -> None:
    try:
        br("comments", "add", epic, "--actor", actor, "--message", text, json=False)
    except Exception:  # noqa: BLE001 - a failed comment must not stop the campaign
        pass


def _one(x: Any) -> dict:
    return (x[0] if x else {}) if isinstance(x, list) else (x or {})


def gate_verdict(br: Callable[..., Any], gid: str) -> tuple[str, str, int]:
    """(state, text, n_revise_comments): state is approved | revise (open gate with a revise: comment) | revise-closed | other (closed, no verdict) | open | gone."""
    try:
        g = _one(br("show", gid))
    except Exception:  # noqa: BLE001
        g = {}
    if not g:
        return "gone", "", 0
    texts = [(c.get("text") or "").strip() for c in g.get("comments") or [] if isinstance(c, dict)]
    revs = [t for t in texts if t.lower().startswith("revise")]
    if g.get("status") != "closed":
        return ("revise", revs[-1], len(revs)) if revs else ("open", "", 0)
    why = (g.get("close_reason") or g.get("reason") or "").strip() or (texts[-1] if texts else "")
    low = why.lower()
    return ("approved" if low.startswith("approved") else "revise-closed" if low.startswith("revise") else "other"), why, len(revs)


def gate_label(br: Callable[..., Any], gid: str | None) -> str:
    if not gid:
        return ""
    try:
        labels = _one(br("show", gid)).get("labels") or []
    except Exception:  # noqa: BLE001
        return ""
    return next((lb.split(":", 1)[1] for lb in labels if lb.startswith("gate:")), "")


def build_ctx(meta_repo: Path, campaign_id: str, cdir: Path, cfg: dict, br: Callable[..., Any],
              series: str | None, camp_budget: dict | None = None, *, dry_run: bool = False,
              log: Callable[[str, dict], None], sleep: Callable[[float], None] | None = None,
              now: Callable[[], float] = time.time, usage_gate: Callable[[], None] | None = None,
              awaiting_ok: bool = False) -> Ctx:
    """The one place a handler's Ctx is wired; shared by run_campaign and run_epic."""
    ctx = Ctx(meta_repo=Path(meta_repo), campaign_id=campaign_id, campaign_dir=Path(cdir),
              budget={**cfg["budget"], **(camp_budget or {}), "series": series},
              dry_run=dry_run, br=br, log=log, sleep=sleep, now=now,
              usage_gate=usage_gate, awaiting_ok=awaiting_ok)
    for k in ("plan_identity", "work_weights"):
        if cfg.get(k) is not None:
            ctx.budget.setdefault(k, cfg[k])
    guard = (cfg.get("usage") or {}).get("call_guard_usd")
    if guard is not None:
        ctx.budget.setdefault("call_guard_usd", guard)
    return ctx


def extension_nodes(br: Callable[..., Any], cfg: dict, cdir: Path, nodes: list[dict], epic: str) -> tuple[list[dict], list[dict]]:
    """Nodes (children of a plan-approved `epic`, with their closures) to append to a campaign, and refusals.

    Refused (with a reason, not appended): a child whose closure cannot be pulled, or that would take the
    campaign's total work over `extend_max_work` (default 2x campaign.max_work). A closure is added atomically.
    """
    from . import pull
    from .handlers import plan as plan_stage
    have = {store.nid(n) for n in nodes}
    cap = float(cfg.get("extend_max_work") or 2 * float(cfg["campaign"]["max_work"]))
    total = sum(float(n.get("work", 0.0)) for n in nodes)
    exclude = store.excluded_epics(Path(cdir).parent, retry_parked=bool(cfg.get("retry_parked", False))) - have
    g = pull._Graph(br, cfg, exclude)
    new: dict[str, dict] = {}
    refused: list[dict] = []
    for kid in plan_stage.child_epics(br, epic):
        if kid.get("status") == "closed" or kid["id"] in have or kid["id"] in new:
            continue
        members, bad = g.closure(kid["id"])
        if bad:
            refused.append({"epic": kid["id"], "why": bad})
            continue
        add = [n for n in pull._nodes_for(g, members, cfg) if store.nid(n) not in have and store.nid(n) not in new]
        work = sum(float(n.get("work", 0.0)) for n in add)
        if total + work > cap:
            refused.append({"epic": kid["id"], "why": f"extension cap: work {total:g} + {work:g} > extend_max_work {cap:g}"})
            continue
        for n in add:
            new[store.nid(n)] = n
        total += work
    return list(new.values()), refused


def run_campaign(cdir: Path, meta_repo: Path, cfg: dict, br: Callable[..., Any],
                 registry: dict[str, Callable], now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] | None = None, dry_run: bool = False,
                 probe: Callable[[], dict] | None = None) -> dict:
    """Run the campaign's nodes in dependency order (see USAGE.md, "Campaign subgraph").

    A node runs when every node in its `after` list is satisfied; ready nodes keep running while others wait.
    Human gates are awaited: when only gates are outstanding the campaign is `waiting` and polls beads every
    gate_poll_s until wait_gate_h passes, then ends `halted: awaiting human` (resume with `campaign run`).
    """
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
    nodes = camp["items"]
    by_id = {store.nid(n): n for n in nodes}
    sleep_fn = sleep or time.sleep
    done_kinds = set(cfg.get("satisfied_by_done_kinds") or [])
    with store.lock(cdir / ".lock"):
        st = store.load_state(cdir)
        st["status"], st["pid"] = "running", __import__("os").getpid()
        st.setdefault("started", iso(now()))
        st.pop("halted", None)      # a resumed run starts clean: blocked and halted-awaiting nodes are re-evaluated
        st.pop("wait_since", None)
        store.save_state(cdir, st)
        t0, fails = now(), 0
        gate = None if dry_run else UsageGate(cdir / "usage.json", cfg.get("usage"), probe=probe, now=now,
                                              sleep=sleep_fn, log=log.event)
        usage_gate = (lambda: gate.wait_for_room(lambda: store.control(cdir))) if gate else None
        halted: str | None = None
        retry_halt = False

        def rec_of(n: dict | str) -> dict:
            return st["items"].get(n if isinstance(n, str) else store.nid(n), {})

        def put(nid: str, rec: dict) -> None:
            old = st["items"].get(nid, {})
            if old.get("revisions"):
                rec.setdefault("revisions", old["revisions"])
            st["items"][nid] = rec
            store.save_state(cdir, st)

        closed_cache: dict[str, bool] = {}

        def epic_closed(epic: str) -> bool:
            if epic not in closed_cache:
                try:
                    closed_cache[epic] = _one(br("show", epic)).get("status") == "closed"
                except Exception:  # noqa: BLE001
                    closed_cache[epic] = False
            return closed_cache[epic]

        def satisfied(nid: str) -> bool:
            n, rec = by_id.get(nid), rec_of(nid)
            if n is None or rec.get("status") != "done":
                return False
            if n["kind"] == "gate" or n.get("stage"):
                return True          # an approved gate; a finished stage (its gate node waits for the human)
            if epic_closed(n["epic"]):
                return True
            kids = [a[6:] for a in rec.get("artifacts") or [] if a.startswith("child:")]
            if kids and all(epic_closed(k) for k in kids):    # an umbrella epic is done when its child epics are closed
                from .handlers import plan as plan_stage
                plan_stage.close_umbrella(br, n["epic"], actor)
                closed_cache[n["epic"]] = True
                return True
            return n["kind"] in done_kinds and not rec.get("awaiting")

        def extend_after_plan(epic: str, gid: str, text: str) -> None:
            """gate:plan approved: needs:plan -> plan:approved, then append the child epics to this campaign."""
            from .handlers import plan as plan_stage
            try:
                if not dry_run:
                    plan_stage.approve(br, epic, actor)
                new, refused = extension_nodes(br, cfg, cdir, nodes, epic)
                if refused:
                    why = "; ".join(f"{r['epic']}: {r['why']}" for r in refused)
                    log.decision("extend_refused", f"plan gate {gid}: {len(refused)} child epic(s) not added to {camp['id']}", why,
                                 authority=gid, refused=refused)
                    if not dry_run:
                        _comment(br, epic, actor, f"campaign {camp['id']}: not extended with {len(refused)} child epic(s) of the "
                                                  f"approved plan ({gid}): {why}. The next pull can pick them up.")
                if new:
                    entry = store.extend_campaign(cdir, camp, new, gid, iso(now()))
                    by_id.update({store.nid(x): x for x in new})
                    log.decision("campaign_extended", f"plan gate {gid} approved: appended {len(new)} node(s) to {camp['id']}",
                                 text[:200], authority=gid, added=entry["added"], prefix_hash=entry["prefix_hash"],
                                 hash=entry["hash"], total_work=camp["total_work"])
            except Exception as exc:  # noqa: BLE001 - an extension failure must not take the campaign down
                log.decision("extend_failed", f"plan gate {gid}: {exc}", traceback.format_exc(limit=3), authority=gid)

        def eval_gate(n: dict) -> str:
            """Look at a gate node: done | parked | reset (stage sent back for one revision) | waiting."""
            nid, of = store.nid(n), n.get("of")
            gid = rec_of(of).get("awaiting") if of else nid
            if not gid:
                put(nid, {"status": "done", "summary": "no gate was needed", "finished": iso(now())})
                return "done"
            state, text, n_rev = gate_verdict(br, gid)
            revisions = rec_of(of or nid).get("revisions", 0)
            if state == "approved":
                if n.get("stage") == "plan" and of:
                    extend_after_plan(n["epic"], gid, text)
                put(nid, {"status": "done", "summary": f"gate {gid} {text[:120]}", "awaiting": gid, "finished": iso(now())})
                log.decision("gate_approved", f"{nid}: gate {gid} approved", text[:200])
                return "done"
            if state.startswith("revise") and of and revisions < 1:
                log.decision("gate_revise", f"{nid}: gate {gid} asks for a revision; re-running {of} once", text[:200])
                st["items"][of] = {"revisions": revisions + 1}
                st["items"].pop(nid, None)
                store.save_state(cdir, st)
                return "reset"
            if state in ("other", "gone", "revise-closed"):   # closed with no verdict, or a second revision on a closed gate
                why = (f"gate {gid} not found" if state == "gone" else f"gate {gid} closed without approved:/revise: ({text[:100] or 'no reason'})"
                       if state == "other" else f"gate {gid} closed with a second revise: ({text[:100]}); revision limit reached")
                put(nid, {"status": "parked", "summary": why, "reason": why, "finished": iso(now())})
                log.decision("item_parked", f"{nid}: {why}", "")
                return "parked"
            put(nid, {"status": "waiting", "awaiting": gid, "summary": f"waiting for gate {gid}",
                      "since": rec_of(nid).get("since") or iso(now())})
            return "waiting"

        def poll_revise(n: dict) -> None:
            """A done epic node waiting at its gate (build): a `revise:` comment re-runs its handler once."""
            nid, rec = store.nid(n), rec_of(n)
            gid = rec.get("awaiting")
            if not gid or rec.get("revisions", 0) >= 1 or epic_closed(n["epic"]):
                return
            state, text, _ = gate_verdict(br, gid)
            if state.startswith("revise"):
                log.decision("gate_revise", f"{nid}: gate {gid} asks for a revision; re-running once", text[:200])
                st["items"][nid] = {"revisions": rec.get("revisions", 0) + 1}
                store.save_state(cdir, st)

        while True:
            ctl = store.control(cdir)
            if ctl or (now() - t0) / 3600 > cfg["max_wall_h"]:
                halted = ctl or "wall-clock cap reached"
                break
            closed_cache.clear()
            for n in nodes:            # a done node at its gate may have been sent back for revision
                if rec_of(n).get("status") == "done" and n["kind"] != "gate" and not n.get("stage") and rec_of(n).get("awaiting") \
                        and any(store.nid(n) in m["after"] for m in nodes):
                    poll_revise(n)
            for n in nodes:            # an umbrella epic that ran while its child epics were open: close it once they are
                if rec_of(n).get("status") == "done" and any(a.startswith("child:") for a in rec_of(n).get("artifacts") or []):
                    satisfied(store.nid(n))
            ready, live, changed = [], [], False
            for n in nodes:
                nid, rec = store.nid(n), rec_of(n)
                if rec.get("status") in store.TERMINAL_ITEM:
                    continue
                dead = next((a for a in n["after"] if rec_of(a).get("status") in ("parked", "failed", "blocked")), None)
                if dead:
                    if rec.get("status") != "blocked" or rec.get("reason") != f"blocked-by {dead}":
                        put(nid, {"status": "blocked", "summary": f"blocked-by {dead}", "reason": f"blocked-by {dead}"})
                        log.decision("item_blocked", f"{nid}: blocked-by {dead}", "a node it depends on parked or failed")
                    continue
                live.append(n)
                if all(satisfied(a) for a in n["after"]):
                    if n["kind"] == "gate":
                        out = eval_gate(n)
                        if out != "waiting":
                            changed = True
                            if out == "parked":
                                live.remove(n)
                    else:
                        ready.append(n)
            if changed:
                continue
            if ready:
                item = ready[0]
                nid = store.nid(item)
                st.pop("wait_since", None)
                handler = registry.get(item.get("kind") or "")
                if handler is None:
                    res = Result("parked", f"no handler for kind {item.get('kind')!r}",
                                 reason=f"no handler registered for kind {item.get('kind')!r}")
                else:
                    ctx = build_ctx(meta_repo, camp["id"], cdir, cfg, br, item.get("series"), camp.get("budget"),
                                    dry_run=dry_run, log=log.event, sleep=sleep, now=now,
                                    usage_gate=usage_gate, awaiting_ok=True)
                    put(nid, {"status": "in_progress", "started": iso(now())})
                    try:
                        if usage_gate:
                            usage_gate()
                        res = handler(item["epic"], ctx)
                    except UsageHalt as exc:
                        res = Result("parked", f"usage ceiling: {exc}", reason=f"usage ceiling: {exc}", retry=True)
                    except UsageInterrupted as exc:
                        res = Result("parked", exc.reason, reason=exc.reason, retry=True)
                    except Exception as exc:  # noqa: BLE001
                        res = Result("failed", f"handler crashed: {exc}", reason=traceback.format_exc(limit=3))
                status = "paused" if res.retry and res.status == "parked" else res.status
                rec = {"status": status, "summary": res.summary, "reason": res.reason,
                       "artifacts": res.artifacts, "cost": res.cost, "finished": iso(now())}
                if res.awaiting and res.status == "done":
                    rec["awaiting"] = res.awaiting
                put(nid, rec)
                log.decision("item_" + res.status, f"{nid} ({item.get('roadmap') or item.get('kind')}): {res.summary}",
                             res.reason or "", evidence=res.artifacts)
                if not dry_run:
                    _comment(br, item["epic"], actor, f"campaign {camp['id']}: {res.status}"
                             + (f" ({nid})" if nid != item["epic"] else "") + f". {res.summary}"
                             + (f" Reason: {res.reason}" if res.reason else ""))
                if status == "paused":
                    halted, retry_halt = res.reason or "paused", True
                    break
                fails = fails + 1 if res.status == "failed" else 0
                if fails >= cfg["max_consecutive_failures"]:
                    halted = f"{fails} failures in a row"
                    break
                continue
            if not live:
                break                                   # everything finished, parked, failed or blocked
            # nothing can run: what are we waiting for?
            ids = {store.nid(n) for n in live}
            awaited: dict[str, dict] = {}
            for n in live:
                for a in n["after"]:
                    r = rec_of(a)
                    if a in ids and r.get("status") != "waiting":
                        continue                         # will run (or be evaluated) itself
                    if satisfied(a) or r.get("status") not in ("done", "waiting"):
                        continue
                    key = r.get("awaiting") or f"epic:{by_id[a]['epic']}"
                    e = awaited.setdefault(key, {"gate": r.get("awaiting"), "node": a, "epic": by_id[a]["epic"],
                                                 "label": gate_label(br, r.get("awaiting")), "unblocks": []})
                    e["unblocks"].append(store.nid(n))
            if not awaited:
                halted = "stuck: " + ", ".join(sorted(ids)) + " cannot run and nothing is awaited"
                break
            awaited_list = list(awaited.values())
            st["awaited"] = awaited_list
            if dry_run:
                halted = "dry run: would wait on " + ", ".join(e["gate"] or e["epic"] for e in awaited_list)
                break
            st["status"] = "waiting"
            since = st.setdefault("wait_since", now())
            seen = st.setdefault("notified", [])
            fresh = [e for e in awaited_list if e["gate"] and e["gate"] not in seen]
            if fresh:
                text = report.render_awaiting(fresh, cfg["continuation"]["gate_assignee"])
                log.decision("awaiting", f"waiting on {len(awaited_list)} gate(s): " + ", ".join(
                    e["gate"] or e["epic"] for e in awaited_list), text)
                seen += [e["gate"] for e in fresh]
                report.notify((cfg.get("report") or {}).get("notify_cmd"), cdir / "log.md", text)
            store.save_state(cdir, st)
            if now() - since > float(cfg.get("wait_gate_h", 24)) * 3600:
                halted = "awaiting human"
                break
            try:
                if usage_gate:
                    usage_gate()
            except (UsageHalt, UsageInterrupted) as exc:
                halted, retry_halt = f"usage: {getattr(exc, 'reason', exc)}", True
                break
            sleep_fn(float(cfg.get("gate_poll_s", 60)))
        pending = [n for n in nodes if rec_of(n).get("status") not in store.TERMINAL_ITEM | {"blocked"}]
        if halted:
            st["status"] = "paused" if retry_halt or halted == "paused" else "halted"
            st["halted"] = {"reason": halted, "at": iso(now())}
            log.decision("halt", f"campaign {camp['id']} stopped: {halted}", "")
        elif not pending:
            st["status"], st["finished"] = "done", iso(now())
            st.pop("awaited", None)
            log.decision("finish", f"campaign {camp['id']} finished", "")
        st["pid"] = None
        if st["status"] == "running":
            st["status"] = "halted"
        store.save_state(cdir, st)
        return st


EXIT = {"done": 0, "failed": 1, "parked": 2}


def run_epic(epic_id: str, cdir_root: Path, meta_repo: Path, cfg: dict, br: Callable[..., Any],
             registry: dict[str, Callable], now: Callable[[], float] = time.time,
             sleep: Callable[[float], None] | None = None, dry_run: bool = False,
             probe: Callable[[], dict] | None = None) -> tuple[int, Result]:
    """Run one epic through its kind's handler in the foreground, with no campaign (no draft/approve).

    Refuses (SystemExit) an epic with no kind: label, an unknown kind or an excluded label; a needs:* label parks it
    (parked, exit 2: a plan/charter stage is still owed). Honours the usage gate and PAUSE/STOP files in
    <cdir_root>/epic-<id>/, logs decisions.jsonl + log.md there, comments the result on the epic. Never merges or
    pushes. Returns (exit code, result): 0 done, 2 parked (retryable), 1 failed.
    """
    from .pull import assess
    full = _one(br("show", epic_id))
    if not full:
        raise SystemExit(f"{epic_id}: cannot read epic")
    needs = sorted(lb for lb in full.get("labels") or [] if lb.startswith("needs:"))
    if needs:   # a plan/charter stage is still owed: say so and park, never expand stages
        why = f"not ready ({', '.join(needs)}): a plan/charter stage is owed; run it via a campaign"
        cdir = Path(cdir_root) / f"epic-{epic_id}"
        DecisionLog(cdir, now=now).decision("item_parked", f"{epic_id}: {why}", "run-epic does not expand stages")
        print(f"{epic_id}: parked, {why}")
        return EXIT["parked"], Result("parked", why, reason=why)
    cand, why = assess(full, cfg)
    if cand is None or cand.kind is None:
        raise SystemExit(f"{epic_id}: refused, {why or 'no kind: label'}")
    handler = registry.get(cand.kind)
    if handler is None:
        raise SystemExit(f"{epic_id}: refused, no handler registered for kind {cand.kind!r}")
    cdir = Path(cdir_root) / f"epic-{epic_id}"
    log = DecisionLog(cdir, now=now)
    actor = cfg.get("actor", "campaign")
    sleep_fn = sleep or time.sleep
    with store.lock(cdir / ".lock"):
        gate = None if dry_run else UsageGate(cdir / "usage.json", cfg.get("usage"), probe=probe, now=now,
                                              sleep=sleep_fn, log=log.event)
        usage_gate = (lambda: gate.wait_for_room(lambda: store.control(cdir))) if gate else None
        ctx = build_ctx(meta_repo, f"epic-{epic_id}", cdir, cfg, br, cand.series, dry_run=dry_run,
                        log=log.event, sleep=sleep, now=now, usage_gate=usage_gate, awaiting_ok=False)
        log.decision("run_epic", f"{epic_id} ({cand.kind}): running in the foreground", "run-epic, no campaign")
        ctl = store.control(cdir)
        try:
            if ctl:
                res = Result("parked", f"{ctl} by control file", reason=f"{ctl} by control file", retry=True)
            else:
                if usage_gate:
                    usage_gate()
                res = handler(epic_id, ctx)
        except UsageHalt as exc:
            res = Result("parked", f"usage ceiling: {exc}", reason=f"usage ceiling: {exc}", retry=True)
        except UsageInterrupted as exc:
            res = Result("parked", exc.reason, reason=exc.reason, retry=True)
        except Exception as exc:  # noqa: BLE001
            res = Result("failed", f"handler crashed: {exc}", reason=traceback.format_exc(limit=3))
        log.decision("item_" + res.status, f"{epic_id} ({cand.kind}): {res.summary}", res.reason or "", evidence=res.artifacts)
        if not dry_run:
            _comment(br, epic_id, actor, f"run-epic: {res.status}. {res.summary}"
                     + (f" Reason: {res.reason}" if res.reason else ""))
    return EXIT[res.status], res
