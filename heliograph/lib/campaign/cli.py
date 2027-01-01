"""campaign CLI: pull | approve | run | run-epic | tick | report | status | pause | resume | stop"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import config, guide, report, store
from .decisions import DecisionLog, iso
from .driver import run_campaign, run_epic
from .handlers import REGISTRY
from .handlers.build import default_br
from .pull import pull
from .tick import tick

from . import outcome
from .handlers.experiment import backfill

def meta_repo_path() -> Path:
    if os.environ.get("HELIOGRAPH_META_REPO"):
        return Path(os.environ["HELIOGRAPH_META_REPO"]).resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import project  # heliograph/lib/project.py
    root = project.project_root()
    if not root:
        raise SystemExit("campaign: not inside a git repo; run from the project root or set HELIOGRAPH_META_REPO")
    return Path(root)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="campaign")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull", help="draft the next campaign from ready epics")
    p.add_argument("--dry-run", action="store_true", help="print the draft without saving it")
    p = sub.add_parser("approve", help="freeze and approve a draft campaign")
    p.add_argument("id")
    p.add_argument("--by", default=os.environ.get("USER", "owner"))
    p = sub.add_parser("run", help="run an approved campaign in the foreground")
    p.add_argument("id")
    p.add_argument("--dry-run", action="store_true", help="handlers validate and plan only")
    p = sub.add_parser("run-epic", help="run one epic through its handler, no campaign; exit 0 done, 2 parked, 1 failed")
    p.add_argument("epic")
    p.add_argument("--dry-run", action="store_true", help="handler validates and plans only")
    p = sub.add_parser("show", help="print a campaign: items, approval, state")
    p.add_argument("id")
    p = sub.add_parser("todo", help="everything waiting on the owner, as numbered steps")
    p.add_argument("--campaign")
    p.add_argument("--json", action="store_true")
    sub.add_parser("parked", help="stopped epics of earlier campaigns that are still open, grouped by reason")
    p = sub.add_parser("outcome", help="close finished experiments as outcome:met / outcome:not-met (no ids: all open ones)")
    p.add_argument("epics", nargs="*")
    p.add_argument("--lab-root")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("not-met", help="list experiments that ran but did not meet their goal")
    p = sub.add_parser("reopen", help="reopen a not-met experiment with a new idea, for the next pull")
    p.add_argument("epic")
    p.add_argument("--series", help="name of the new series")
    p.add_argument("--resume", action="store_true", help="keep the series: continue a finished single series into the series loop")
    p.add_argument("--idea", required=True)
    sub.add_parser("tick", help="one idempotent step for cron: start, continue, draft, report")
    sub.add_parser("report", help="write the digest now")
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    for name in ("pause", "resume", "stop"):
        p = sub.add_parser(name)
        p.add_argument("id")
    a = ap.parse_args(argv)

    meta = meta_repo_path()
    cfg = config.load(meta)
    root = config.campaigns_root(meta, cfg)
    br = default_br(meta)
    now = time.time()

    if a.cmd == "pull":
        camp = pull(root, cfg, br, now, save=not a.dry_run)
        print(json.dumps(camp, indent=2) if camp else "nothing ready to pull")
    elif a.cmd == "approve":
        cdir = root / a.id
        store.approve(cdir, a.by, iso(now))
        DecisionLog(cdir).decision("approve", f"{a.id} approved by {a.by}", "manual approval")
        print(f"approved {a.id}")
    elif a.cmd == "show":
        cdir = root / a.id
        st = store.load_state(cdir)
        print(json.dumps({"campaign": store.load_campaign(cdir), "state": st}, indent=2))
        if st.get("awaited"):
            print("\nAwaiting (each needs a human):\n" + report.render_awaiting(st["awaited"], cfg["continuation"]["gate_assignee"]))
    elif a.cmd == "todo":
        owner, ini = cfg["continuation"]["gate_assignee"], guide.scope_initiatives(meta, cfg)
        guide.approve_merged_gates(br, initiatives=ini, meta=meta)
        if a.campaign:
            items = guide.collect(root, meta, br, None, owner, a.campaign, cfg["retry_parked"], initiatives=ini)
            print(json.dumps([i.to_dict() for i in items], indent=2) if a.json else guide.render(items))
        else:
            t = guide.build_todo(root, meta, br, None, owner, ini, cfg["retry_parked"])
            if a.json:
                print(json.dumps([{**i.to_dict(), "section": sec} for sec, its in
                                  (("needs", t.needs), ("stopped", t.stopped), ("earlier", t.old)) for i in its], indent=2))
            else:
                print(guide.render_todo(t, f"Nothing needs you. {guide.doing_line(root, br, ini)}"))
    elif a.cmd == "parked":
        t = guide.build_todo(root, meta, br, None, cfg["continuation"]["gate_assignee"], guide.scope_initiatives(meta, cfg), cfg["retry_parked"])
        print(guide.render_parked(t.old))
    elif a.cmd == "run":
        st = run_campaign(root / a.id, meta, cfg, br, REGISTRY, dry_run=a.dry_run)
        print(f"{a.id}: {st['status']}")
    elif a.cmd == "run-epic":
        code, res = run_epic(a.epic, root, meta, cfg, br, REGISTRY, dry_run=a.dry_run)
        print(f"{a.epic}: {res.status}. {res.summary}" + (f" ({res.reason})" if res.reason else ""))
        return code
    elif a.cmd == "outcome":
        for line in backfill(br, meta, cfg, a.epics, a.lab_root, cfg.get("actor", "campaign"), a.dry_run):
            print(line)
    elif a.cmd == "not-met":
        for e in outcome.listing(br):
            print(f"{e['id']}  {e.get('title', '')}\n    {e.get('close_reason') or ''}")
    elif a.cmd == "reopen":
        try:
            outcome.reopen(br, root, a.epic, a.idea, a.series, cfg.get("actor", "campaign"), a.resume)
        except outcome.Refused as exc:
            raise SystemExit(f"campaign reopen: {exc}")
        print(f"reopened {a.epic} with series {a.series or 'unchanged'}; the next `campaign pull` can take it")
    elif a.cmd == "tick":
        try:
            for n in tick(meta, cfg, br, now):
                print(n)
        except store.Busy:
            print("another tick is running")
    elif a.cmd == "report":
        root.mkdir(parents=True, exist_ok=True)
        text = report.build_digest(root, now - cfg["report"]["every_h"] * 3600, now, br,
                                   todo=report.todo_top(root, meta, cfg, br))
        path = report.write_digest(root, text, now)
        report.notify(cfg["report"].get("notify_cmd"), path, text)
        print(path)
    elif a.cmd == "status":
        rows = []
        for cid in store.list_ids(root):
            st = store.load_state(root / cid)
            camp = store.load_campaign(root / cid)
            rows.append({"id": cid, "status": st["status"], "items": {store.nid(i): st["items"].get(store.nid(i), {}).get("status", "pending")
                                                                      for i in camp["items"]}})
        if a.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(f"{r['id']}  {r['status']}")
                for e, s in r["items"].items():
                    print(f"    {e}  {s}")
            if not rows:
                print("no campaigns")
    else:  # pause / resume / stop: control files
        cdir = root / a.id
        flag = {"pause": "PAUSE", "stop": "STOP"}.get(a.cmd)
        if flag == "STOP":
            store.stop(cdir, iso(now))
        elif flag:
            (cdir / flag).write_text(iso(now))
        else:
            if store.control(cdir):     # the dashboard's buttons go stale on this, also after a new pause
                (cdir / "RESUMED").write_text(iso(now))
            for f in ("PAUSE", "STOP"):
                (cdir / f).unlink(missing_ok=True)
            store.unstop(cdir)
        print(f"{a.cmd}: {a.id}")
    return 0
