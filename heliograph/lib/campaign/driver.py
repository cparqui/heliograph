"""Run one approved campaign: each item's handler in order, results recorded to beads and the log."""
from __future__ import annotations

import hashlib
import json
import os
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from . import outcome, report, reposync, store
from .decisions import DecisionLog, iso
from .types import Ctx, Result
from ledger import default_ledger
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


def _safe_show(br: Callable[..., Any], issue: str) -> Any:
    try:
        return br("show", issue)
    except Exception:  # noqa: BLE001
        return {}


def gate_label(br: Callable[..., Any], gid: str | None) -> str:
    if not gid:
        return ""
    try:
        labels = _one(br("show", gid)).get("labels") or []
    except Exception:  # noqa: BLE001
        return ""
    return next((lb.split(":", 1)[1] for lb in labels if lb.startswith("gate:")), "")


def drain_cleanups(br: Callable[..., Any], epic: str, actor: str, log: DecisionLog) -> None:
    """Move the cleanup reports of agents and runs into the campaign log and tell the owner on the epic."""
    path = log.dir / "cleanups.jsonl"
    try:
        lines = path.read_text().splitlines()
        path.unlink()
    except OSError:
        return
    for line in lines:
        what = json.loads(line)["what"]
        log.decision("cleanup", what)
        _comment(br, epic, actor, what)


def record_outcome(br: Callable[..., Any], epic: str, res: Result, actor: str, log: DecisionLog) -> None:
    """Keep the tracker in step with an experiment that ran to the end: close it with its outcome."""
    drain_cleanups(br, epic, actor, log)
    if res.status != "done" or not res.outcome:
        return
    branch = [a for a in res.artifacts if a.startswith("lab-branch:")]
    try:
        if outcome.record(br, epic, res.outcome == "met", "; ".join([res.summary, *branch]), actor):
            log.decision("outcome", f"{epic}: closed as outcome:{res.outcome}", res.summary)
    except Exception as exc:  # noqa: BLE001 - reported, never takes the campaign down
        log.decision("outcome_failed", f"{epic}: {exc}", "apply it later with `campaign outcome`")
        _comment(br, epic, actor, f"campaign: could not record outcome:{res.outcome}. {exc}")


def build_ctx(meta_repo: Path, campaign_id: str, cdir: Path, cfg: dict, br: Callable[..., Any],
              series: str | None, camp_budget: dict | None = None, *, dry_run: bool = False,
              log: Callable[[str, dict], None], sleep: Callable[[float], None] | None = None,
              now: Callable[[], float] = time.time, usage_gate: Callable[[], None] | None = None,
              awaiting_ok: bool = False, usage_lease: Callable[[str], Any] | None = None) -> Ctx:
    """The one place a handler's Ctx is wired; shared by run_campaign and run_epic."""
    os.environ["HELIOGRAPH_CLEAN_LOG"] = str(Path(cdir).resolve() / "cleanups.jsonl")
    ctx = Ctx(meta_repo=Path(meta_repo), campaign_id=campaign_id, campaign_dir=Path(cdir),
              budget={**cfg["budget"], **(camp_budget or {}), "series": series},
              dry_run=dry_run, br=br, log=log, sleep=sleep, now=now,
              usage_gate=usage_gate, awaiting_ok=awaiting_ok, usage_lease=usage_lease)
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


def make_gate(cdir: Path, cfg: dict, probe: Callable[[], dict] | None, now: Callable[[], float],
              sleep: Callable[[float], None], log: Callable[[str, dict], None]) -> tuple[Any, Any]:
    """The usage gate of one campaign/run-epic, on the machine-wide ledger: (wait-for-room, lease) callables."""
    gate = UsageGate(cdir / "usage.json", cfg.get("usage"), probe=probe, now=now, sleep=sleep, log=log,
                     ledger=default_ledger())
    control = lambda: store.control(cdir)  # noqa: E731
    return (lambda: gate.wait_for_room(control)), (lambda label: gate.acquire(label, control=control))


def epic_sig(br: Callable[..., Any], epic: str) -> str:
    """Fingerprint of what the owner can change by hand: assignee + labels of the epic and its tasks."""
    try:
        full = _one(br("show", epic))
        parts: list[Any] = [full.get("assignee"), sorted(full.get("labels") or [])]
        for d in full.get("dependents") or []:
            if d.get("dependency_type") == "parent-child":
                t = _one(br("show", d["id"]))
                parts.append([d["id"], t.get("assignee"), sorted(t.get("labels") or [])])
        return hashlib.sha1(json.dumps(parts, default=str).encode()).hexdigest()[:12]
    except Exception:  # noqa: BLE001
        return ""


def task_of(rec: dict) -> str | None:
    return next((a[5:] for a in rec.get("artifacts") or [] if a.startswith("task:")), None)


def owner_marker(br: Callable[..., Any], actor: str, epic: str, rec: dict) -> tuple[str, str] | None:
    """What the owner did to a stopped item since its `seen` baseline and the runner has not processed yet:
    drop | retry | answer | changed. None without a baseline. The driver and the owner's lists share this rule."""
    seen = rec.get("seen")
    if seen is None:
        return None

    def word(text: str) -> str:
        w = (text or "").strip().lower().split(None, 1)
        return w[0].rstrip(":.!,") if w else ""

    def fresh(issue: str, skip: int) -> list[str]:
        try:
            cs = _one(br("show", issue)).get("comments") or []
        except Exception:  # noqa: BLE001
            return []
        return [(c.get("text") or "") for c in cs[skip:] if isinstance(c, dict)
                and (c.get("author") or "") != actor and not (c.get("text") or "").startswith("campaign ")]

    new = fresh(epic, int(seen.get("epic", 0)))
    if any(word(t) == "drop" for t in new):
        return "drop", "owner asked to drop it"
    if any(word(t) == "retry" for t in new):
        return "retry", "retry marker on the epic"
    t = task_of(rec)
    if rec.get("kind") == "question" and t:
        ans = fresh(t, int(seen.get("task", 0)))
        if ans:
            return "answer", ans[-1][:200]
    if seen.get("sig") and epic_sig(br, epic) != seen["sig"]:
        return "changed", "epic or task assignee/labels changed"
    return None


def run_campaign(cdir: Path, meta_repo: Path, cfg: dict, br: Callable[..., Any],
                 registry: dict[str, Callable], now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] | None = None, dry_run: bool = False,
                 probe: Callable[[], dict] | None = None) -> dict:
    """`_run_campaign`, never leaving the state saying a runner is at work after it died on an error."""
    try:
        return _run_campaign(cdir, meta_repo, cfg, br, registry, now, sleep, dry_run, probe)
    except BaseException as exc:
        if not dry_run:
            _mark_crashed(Path(cdir), exc, now)
        raise


def _mark_crashed(cdir: Path, exc: BaseException, now: Callable[[], float]) -> None:
    try:
        st = store.load_state(cdir)
        if st.get("pid") != os.getpid() or st.get("status") not in ("running", "waiting"):
            return      # another runner's state, or already settled
        st["status"], st["pid"] = "halted", None
        st["halted"] = {"reason": f"driver error: {type(exc).__name__}: {str(exc)[:200]}", "at": iso(now())}
        store.save_state(cdir, st)
    except Exception:  # noqa: BLE001 - the original error is the one to report
        pass


def _run_campaign(cdir: Path, meta_repo: Path, cfg: dict, br: Callable[..., Any],
                  registry: dict[str, Callable], now: Callable[[], float], sleep: Callable[[float], None] | None,
                  dry_run: bool, probe: Callable[[], dict] | None) -> dict:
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
        st["status"], st["pid"] = "running", os.getpid()
        st.setdefault("started", iso(now()))
        st.pop("halted", None)      # a resumed run starts clean: blocked and halted-awaiting nodes are re-evaluated
        st.pop("wait_since", None)
        for n in nodes:  # feature '#charter' nodes parked by the experiment handler run again
            rec = st["items"].get(store.nid(n)) or {}
            if n.get("stage") == "charter" and str(rec.get("reason")).startswith("budget['series'] missing") \
                    and "kind:feature" in (_one(_safe_show(br, n["epic"])).get("labels") or []):
                del st["items"][store.nid(n)]
        store.save_state(cdir, st)
        t0, fails = now(), 0
        usage_gate, usage_lease = (None, None) if dry_run else make_gate(cdir, cfg, probe, now, sleep_fn, log.event)
        halted: str | None = None
        retry_halt = False
        do_sync = reposync.enabled(cfg) and not dry_run
        if do_sync:
            reposync.sync_repos(meta_repo, list(cfg.get("repos") or []) + [r for r in (reposync.epic_repo(_one(_safe_show(br, n["epic"])))
                                for n in nodes if n["kind"] != "gate" and n.get("epic")) if r], log.decision)

        def rec_of(n: dict | str) -> dict:
            return st["items"].get(n if isinstance(n, str) else store.nid(n), {})

        def put(nid: str, rec: dict) -> None:
            old = st["items"].get(nid, {})
            for k in ("revisions", "attempts", "resumes", "hours", "told"):
                if old.get(k):
                    rec.setdefault(k, old[k])
            st["items"][nid] = rec
            store.save_state(cdir, st)

        retry_cfg = cfg.get("retry") or {}
        poll_s = float(cfg.get("gate_poll_s", 60))
        last_poll: list[float | None] = [None]

        def retry_delay(kind: str, attempts: int) -> tuple[float, int] | None:
            """(seconds to wait, max attempts) for the next automatic retry of a park of this kind, or None."""
            pol = retry_cfg.get(kind) or {}
            back = pol.get("backoff_min") or []
            mx = int(pol.get("max", len(back)))
            if not back or attempts >= mx:
                return None
            return float(back[min(attempts, len(back) - 1)]) * 60, mx

        def n_comments(issue: str) -> int:
            try:
                return len(_one(br("show", issue)).get("comments") or [])
            except Exception:  # noqa: BLE001
                return 0

        def baseline(n: dict, rec: dict) -> dict:
            """What the owner has not yet acted on: comment counts and a fingerprint, taken once the item stopped."""
            t = task_of(rec)
            return {"epic": n_comments(n["epic"]), "task": n_comments(t) if t else 0, "sig": epic_sig(br, n["epic"])}

        def owner_action(n: dict, rec: dict) -> tuple[str, str] | None:
            """(what, detail) when the owner acted on a stopped item: resolved | drop | retry | answer | changed."""
            if epic_closed(n["epic"]):
                return "resolved", f"epic {n['epic']} closed"
            if rec.get("seen") is None:       # a stop recorded before this existed: start watching from now
                rec["seen"] = baseline(n, rec)
                put(store.nid(n), rec)
                return None
            return owner_marker(br, actor, n["epic"], rec)

        def poll_stopped() -> bool:
            """Re-read stopped items: resume (or resolve / drop) the ones the owner acted on. True if any changed."""
            changed_any = False
            for n in nodes:
                nid, rec = store.nid(n), rec_of(n)
                if rec.get("status") not in store.STOPPED_ITEM:
                    continue
                act = owner_action(n, rec)
                if not act:
                    continue
                what, detail = act
                changed_any = True
                if what == "resolved":
                    put(nid, {"status": "resolved", "summary": f"epic {n['epic']} closed meanwhile", "finished": iso(now())})
                    log.decision("item_resolved", f"{nid}: stopped, but epic {n['epic']} closed meanwhile; marked resolved", detail)
                elif what == "drop":
                    put(nid, {"status": "dropped", "summary": "dropped by the owner", "finished": iso(now())})
                    log.decision("item_dropped", f"{nid}: dropped by the owner", detail)
                    if not dry_run:
                        _comment(br, n["epic"], actor, f"campaign {camp['id']}: {nid} dropped; dependents are blocked.")
                else:
                    log.decision("item_resumed", f"{nid}: owner acted ({what}); resuming in {camp['id']}", detail)
                    st["items"][nid] = {"resumes": rec.get("resumes", 0) + 1}
                    store.save_state(cdir, st)
                st.pop("wait_since", None)
                if isinstance(st.get("notified"), list) and f"stopped:{nid}" in st["notified"]:
                    st["notified"].remove(f"stopped:{nid}")
            return changed_any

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
            if n is None or rec.get("status") not in ("done", "resolved"):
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
                    # every child, also one the extension refuses below: a later pull or run-epic needs its assignees too
                    plan_stage.assign_children(br, meta_repo, epic, None, actor,
                                               lambda name, **data: log.event(name, {"epic": epic, **data}))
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
                if do_sync:   # the owner merged the PR: bring that checkout up to date so nobody has to pull
                    g = _one(_safe_show(br, gid))
                    if "gate:build-to-deploy" in (g.get("labels") or []):
                        reposync.sync_repos(meta_repo, [r for r in [reposync.epic_repo(g)] if r], log.decision)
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
            if last_poll[0] is None or now() - last_poll[0] >= poll_s:
                last_poll[0] = now()
                if not dry_run:
                    approve_merges(br, cfg, log, meta_repo)
                    closed_cache.clear()
                poll_stopped()
            for n in nodes:            # a done node at its gate may have been sent back for revision
                if rec_of(n).get("status") == "done" and n["kind"] != "gate" and not n.get("stage") and rec_of(n).get("awaiting") \
                        and any(store.nid(n) in m["after"] for m in nodes):
                    poll_revise(n)
            for n in nodes:            # an umbrella epic that ran while its child epics were open: close it once they are
                if rec_of(n).get("status") == "done" and any(a.startswith("child:") for a in rec_of(n).get("artifacts") or []):
                    satisfied(store.nid(n))
            for n in nodes:            # an item held by a gate goes back in the queue once the gate is answered
                nid, rec = store.nid(n), rec_of(n)
                if rec.get("status") == "waiting" and rec.get("rerun") \
                        and gate_verdict(br, rec["awaiting"])[0] in ("approved", "revise-closed", "other"):
                    st["items"][nid] = {k: rec[k] for k in ("revisions", "attempts", "resumes", "hours") if k in rec}
                    st.pop("wait_since", None)
                    store.save_state(cdir, st)
                    log.decision("item_resumed", f"{nid}: gate {rec['awaiting']} answered; running it again", "")
            ready, live, changed, timers = [], [], False, []
            for n in nodes:
                nid, rec = store.nid(n), rec_of(n)
                if rec.get("status") in store.TERMINAL_ITEM or rec.get("status") in store.STOPPED_ITEM:
                    continue
                dead = next((a for a in n["after"] if rec_of(a).get("status") in ("parked", "failed", "blocked", "dropped", "carried")), None)
                if dead:
                    why = f"blocked-by {dead}" + (" (dropped by the owner)" if rec_of(dead).get("status") == "dropped" else "")
                    if rec.get("status") != "blocked" or rec.get("reason") != why:
                        put(nid, {"status": "blocked", "summary": why, "reason": why})
                        log.decision("item_blocked", f"{nid}: {why}", "a node it depends on stopped or was dropped")
                    continue
                live.append(n)
                if rec.get("status") == "waiting" and rec.get("rerun"):
                    continue
                if rec.get("status") == "retry_wait" and now() < float(rec.get("retry_at", 0)):
                    timers.append(float(rec["retry_at"]))
                    continue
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
                                    usage_gate=usage_gate, awaiting_ok=True, usage_lease=usage_lease)
                    put(nid, {"status": "in_progress", "started": iso(now())})
                    cap_h = (camp.get("hours") or {}).get("experiment_cap") or cfg["campaign"].get("experiment_cap_h")
                    ctx.cap_s = float(cap_h) * 3600 if cap_h else None
                    waited = [0.0]
                    if ctx.usage_lease:       # time spent waiting for budget is not run time
                        def lease(label: str, _l=ctx.usage_lease, _w=waited):
                            t = now()
                            try:
                                return _l(label)
                            finally:
                                _w[0] += now() - t
                        ctx.usage_lease = lease
                    ran_from = None
                    stuck = None
                    if do_sync:   # refresh the repos this stage needs; local changes park it transiently, offline is only logged
                        need = [r for r in [reposync.epic_repo(_one(_safe_show(br, item["epic"])))] if r]
                        synced = reposync.sync_repos(meta_repo, list(cfg.get("repos") or []) + need, log.decision)
                        stuck = reposync.blocked(synced, need)
                    try:
                        if stuck:
                            res = Result("parked", f"{stuck}: {reposync.PARK_REASON}", reason=reposync.PARK_REASON,
                                         kind="transient")
                        else:
                            if usage_gate:
                                usage_gate()
                            ran_from = now()
                            res = handler(item["epic"], ctx)
                    except UsageHalt as exc:
                        res = Result("parked", f"usage ceiling: {exc}", reason=f"usage ceiling: {exc}", retry=True)
                    except UsageInterrupted as exc:
                        res = Result("parked", exc.reason, reason=exc.reason, retry=True)
                    except Exception as exc:  # noqa: BLE001
                        res = Result("failed", f"handler crashed: {exc}", reason=traceback.format_exc(limit=3), kind="crash")
                ran = max(0.0, now() - ran_from - waited[0]) / 3600 if ran_from is not None else 0.0
                if "run_s" in res.cost:        # the experiment counts its own, over every attempt in this campaign
                    hours = res.cost["run_s"] / 3600
                else:
                    hours = float(rec_of(nid).get("hours", 0.0)) + ran
                st["items"].setdefault(nid, {})["hours"] = round(hours, 3)
                if res.wait_s and not dry_run:
                    put(nid, {"status": "retry_wait", "retry_at": now() + res.wait_s, "summary": res.summary,
                              "reason": res.reason, "artifacts": res.artifacts, "cost": res.cost})
                    if st["items"][nid].get("told") != res.summary:
                        st["items"][nid]["told"] = res.summary
                        store.save_state(cdir, st)
                        log.decision("item_fixing", f"{nid}: {res.summary}; other work goes on", "")
                        _comment(br, item["epic"], actor, f"campaign {camp['id']}: {res.summary} ({nid}).")
                    continue
                held = None
                if res.status == "parked" and not dry_run:
                    held = next((a[5:] for a in res.artifacts if a.startswith("gate:")
                                 and gate_verdict(br, a[5:])[0] in ("open", "revise")), None)
                if held:        # only this item (and what depends on it) waits for the owner
                    put(nid, {"status": "waiting", "rerun": True, "awaiting": held, "summary": res.summary,
                              "reason": res.reason, "artifacts": res.artifacts, "cost": res.cost, "since": iso(now())})
                    log.decision("item_waiting", f"{nid}: waiting for gate {held}; other work goes on", res.reason or "",
                                 evidence=res.artifacts)
                    _comment(br, item["epic"], actor, f"campaign {camp['id']}: waiting ({nid}). {res.summary}")
                    fails = 0
                    continue
                status = "paused" if res.retry and res.status == "parked" else "carried" if res.carried else res.status
                rec = {"status": status, "summary": res.summary, "reason": res.reason,
                       "artifacts": res.artifacts, "cost": res.cost, "finished": iso(now())}
                if res.awaiting and res.status == "done":
                    rec["awaiting"] = res.awaiting
                if status in store.STOPPED_ITEM:
                    rec["kind"] = res.kind or "other"
                    attempts = int(rec_of(nid).get("attempts", 0))
                    nxt = retry_delay(rec["kind"], attempts)
                    if nxt is not None:       # transient / crash: try again in this campaign, quietly
                        rec.update(status="retry_wait", attempts=attempts + 1, retry_at=now() + nxt[0])
                        put(nid, rec)
                        log.decision("item_retry", f"{nid}: {rec['kind']} {res.status} ({res.summary[:120]}); retry "
                                     f"{attempts + 1}/{nxt[1]} in {nxt[0] / 60:g} min", res.reason or "", evidence=res.artifacts)
                        continue
                    rec["parked_at"] = iso(now())
                put(nid, rec)
                log.decision("item_" + ("carried" if res.carried else res.status), f"{nid} ({item.get('roadmap') or item.get('kind')}): {res.summary}",
                             res.reason or "", evidence=res.artifacts)
                if not dry_run:
                    _comment(br, item["epic"], actor, f"campaign {camp['id']}: {res.status}"
                             + (f" ({nid})" if nid != item["epic"] else "") + f". {res.summary}"
                             + (f" Reason: {res.reason}" if res.reason else ""))
                    record_outcome(br, item["epic"], res, actor, log)
                if status in store.STOPPED_ITEM:
                    st["items"][nid].update(seen=baseline(item, st["items"][nid]))   # after our own comment above
                    store.save_state(cdir, st)
                    if not dry_run:
                        tried = st["items"][nid].get("attempts", 0)
                        report.notify((cfg.get("report") or {}).get("notify_cmd"), cdir / "log.md",
                                      f"{nid} stopped ({st['items'][nid]['kind']})" + (f" after {tried} automatic retries" if tried else "")
                                      + f": {res.summary[:300]}\nRetry: br comments add {item['epic']} --message \"retry\"")
                        st.setdefault("notified", []).append(f"stopped:{nid}")
                if status == "paused":
                    halted, retry_halt = res.reason or "paused", True
                    break
                fails = fails + 1 if res.status == "failed" else 0
                if fails >= cfg["max_consecutive_failures"]:
                    halted = f"{fails} failures in a row"
                    break
                continue
            stopped = [store.nid(n) for n in nodes if rec_of(n).get("status") in store.STOPPED_ITEM]
            if not live and not stopped:
                break                                   # everything finished, dropped or blocked
            # nothing can run: what are we waiting for?
            ids = {store.nid(n) for n in live}
            awaited: dict[str, dict] = {}
            for n in live:
                held = rec_of(n)
                if held.get("status") == "waiting" and held.get("rerun"):
                    awaited.setdefault(held["awaiting"], {"gate": held["awaiting"], "node": store.nid(n), "epic": n["epic"],
                                                          "label": gate_label(br, held["awaiting"]), "unblocks": []}
                                       )["unblocks"].append(store.nid(n))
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
            if not awaited and not timers and not stopped:
                halted = "stuck: " + ", ".join(sorted(ids)) + " cannot run and nothing is awaited"
                break
            awaited_list = list(awaited.values())
            st["awaited"] = awaited_list
            st["stopped"] = stopped
            if dry_run:
                halted = "dry run: would wait on " + ", ".join([e["gate"] or e["epic"] for e in awaited_list] + stopped
                                                               + ["retry timers"] * bool(timers))
                break
            st["status"] = "waiting"
            since = st.setdefault("wait_since", now())
            seen = st.setdefault("notified", [])
            fresh = [e for e in awaited_list if e["gate"] and e["gate"] not in seen]
            if fresh:
                text = report.render_awaiting(fresh, cfg["continuation"]["gate_assignee"])
                plain = report.render_waiting_plain(fresh, br)
                log.decision("awaiting", f"waiting on {len(awaited_list)} gate(s): " + ", ".join(
                    e["gate"] or e["epic"] for e in awaited_list), text)
                seen += [e["gate"] for e in fresh]
                report.notify((cfg.get("report") or {}).get("notify_cmd"), cdir / "log.md", plain)
            # waiting on nothing but an unclosed epic: say so, once it has outlasted the next merge check
            from .guide import Beads, unclosed_epics
            stuck_on = unclosed_epics(camp, st, Beads(br))
            if timers or len(stuck_on) != len(awaited_list):
                stuck_on = []
            first = st.get("unclosed_since") or {}
            st["unclosed_since"] = {e["epic"]: first.get(e["epic"], now()) for e in stuck_on}
            for e in stuck_on:
                key = f"unclosed:{e['epic']}"
                if key not in seen and now() - st["unclosed_since"][e["epic"]] >= poll_s:
                    seen.append(key)
                    text = (f"The campaign waits only on {e['epic']}, which is finished but still open. "
                            "`campaign todo` says what to do.")
                    log.decision("awaiting_unclosed", f"{e['epic']}: finished but still open", text)
                    report.notify((cfg.get("report") or {}).get("notify_cmd"), cdir / "log.md", text)
            store.save_state(cdir, st)
            if not timers and now() - since > float(cfg.get("wait_gate_h", 24)) * 3600:
                halted = "awaiting human"
                break
            try:
                if usage_gate:
                    usage_gate()
            except (UsageHalt, UsageInterrupted) as exc:
                halted, retry_halt = f"usage: {getattr(exc, 'reason', exc)}", True
                break
            sleep_fn(min(poll_s, max(1.0, min(timers) - now())) if timers else poll_s)
        pending = [n for n in nodes if rec_of(n).get("status") not in store.TERMINAL_ITEM | {"blocked"}]
        if store.control(cdir) == "stopped" and (halted or pending):
            halted, retry_halt = "stopped", False      # a stop is final for this campaign, whatever the step returned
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


def approve_merges(br: Callable[..., Any], cfg: dict, log: DecisionLog, meta_repo: Path) -> None:
    """The owner merging a gate's PR(s) approves it and closes its build epic; record both."""
    from .guide import approve_merged_gates
    closed: list[tuple[dict, str]] = []
    for g, reason in approve_merged_gates(br, (cfg.get("budget") or {}).get("gh"), meta=meta_repo, closed=closed):
        log.decision("gate_merged", f"gate {g['id']} {reason}", "its pull request(s) are merged", authority=g["id"])
    for g, epic in closed:
        log.decision("epic_closed", f"{epic}: closed, the pull request(s) of gate {g['id']} are merged", "",
                     authority=g["id"])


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
    cdir = Path(cdir_root) / f"epic-{epic_id}"
    if not dry_run:
        approve_merges(br, cfg, DecisionLog(cdir, now=now), meta_repo)
    full = _one(br("show", epic_id))
    if not full:
        raise SystemExit(f"{epic_id}: cannot read epic")
    needs = sorted(lb for lb in full.get("labels") or [] if lb.startswith("needs:"))
    if needs:   # a plan/charter stage is still owed: say so and park, never expand stages
        why = f"not ready ({', '.join(needs)}): a plan/charter stage is owed; run it via a campaign"
        DecisionLog(cdir, now=now).decision("item_parked", f"{epic_id}: {why}", "run-epic does not expand stages")
        print(f"{epic_id}: parked, {why}")
        return EXIT["parked"], Result("parked", why, reason=why)
    cand, why = assess(full, cfg)
    if cand is None or cand.kind is None:
        raise SystemExit(f"{epic_id}: refused, {why or 'no kind: label'}")
    handler = registry.get(cand.kind)
    if handler is None:
        raise SystemExit(f"{epic_id}: refused, no handler registered for kind {cand.kind!r}")
    # a charter may be approved while the epic is blocked; the work behind it may not start until it is unblocked
    if outcome.approved_charter(br, full) and (waits := outcome.open_blockers(br, full)):
        why = f"charter approved; waits on {', '.join(waits)}"
        DecisionLog(cdir, now=now).decision("item_parked", f"{epic_id}: {why}", "")
        print(f"{epic_id}: parked, {why}")
        return EXIT["parked"], Result("parked", why, reason=why, retry=True)
    log = DecisionLog(cdir, now=now)
    actor = cfg.get("actor", "campaign")
    sleep_fn = sleep or time.sleep
    with store.lock(cdir / ".lock"):
        usage_gate, usage_lease = (None, None) if dry_run else make_gate(cdir, cfg, probe, now, sleep_fn, log.event)
        ctx = build_ctx(meta_repo, f"epic-{epic_id}", cdir, cfg, br, cand.series, dry_run=dry_run,
                        log=log.event, sleep=sleep, now=now, usage_gate=usage_gate, awaiting_ok=False,
                        usage_lease=usage_lease)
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
            record_outcome(br, epic_id, res, actor, log)
    return EXIT[res.status], res
