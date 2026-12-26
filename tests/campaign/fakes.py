"""In-memory fake of br + dispatch.sh + the passage of time."""
from __future__ import annotations

import copy
import json
from pathlib import Path

START = 1_800_000_000.0   # fake epoch (2027-01-15T08:00:00Z)

CREATE_FLAGS = {"--type", "--priority", "--parent", "--assignee", "--labels", "--description", "--deps",
                "--slug", "--actor", "--json"}
UPDATE_FLAGS = {"--status", "--assignee", "--design", "--add-label", "--remove-label", "--actor", "--json"}
EQ_ONLY = {"--design"}           # text may start with a dash/quote: must be passed as --design=<text>


def check_flags(cmd, args, valid):
    """Reject flags the real br does not have (the fake used to accept anything)."""
    i = 2                                    # args[0]=cmd, args[1]=title/id
    while i < len(args):
        tok = args[i]
        if not tok.startswith("--"):
            raise AssertionError(f"br {cmd}: unexpected positional {tok!r} in {args}")
        name, eq, _ = tok.partition("=")
        if name not in valid:
            raise AssertionError(f"br {cmd}: unknown flag {name} in {args}")
        if name in EQ_ONLY and not eq:
            raise AssertionError(f"br {cmd}: {name} must be passed as {name}=<text> in {args}")
        i += 1 if (eq or name == "--json") else 2


class World:
    def __init__(self, tmp: Path):
        self.meta = tmp / "meta"
        self.camp = tmp / "campaign"
        self.camp.mkdir(parents=True)
        for role in ("engineer", "integrator"):
            (self.meta / ".claude" / "roles").mkdir(parents=True, exist_ok=True)
            (self.meta / ".claude" / "roles" / f"{role}.yaml").write_text("tools: [Bash]\n")
        for who, role in (("ann", "engineer"), ("bob", "engineer"), ("ivy", "integrator")):
            d = self.meta / ".claude" / "agents" / who
            d.mkdir(parents=True)
            (d / "roles.yaml").write_text(f"roles:\n  - name: {role}\n    granted_at: x\n")
        (self.meta / ".claude" / "dispatch-logs").mkdir(parents=True)
        self.t = START
        self.issues: dict[str, dict] = {}
        self.parent: dict[str, str] = {}
        self.deps: dict[str, list[tuple[str, str]]] = {}
        self.calls: list[tuple] = []            # ("dispatch", id, action, dry) / ("sleep", s) / ("br", args)
        self.plans: dict[str, list] = {}        # task_id -> list of (delay_s, fn(world, task_id))
        self.events: list[tuple[float, str, object]] = []
        self.refuse: list[dict] = []            # queued dispatch refusals (consumed first)
        self.created: list[list] = []
        self.logs: list[tuple[str, dict]] = []
        self.n = 0
        self.add("E1", "epic", "open", labels=["initiative:demo", "repo:heliograph"])

    # ---- model -----------------------------------------------------------
    def add(self, id, typ="task", status="open", assignee=None, parent=None, deps=(), labels=(),
            priority=2, **extra):
        self.issues[id] = dict(id=id, title=f"title {id}", issue_type=typ, status=status,
                               assignee=assignee, priority=priority, labels=list(labels),
                               comments=[], description="", **extra)
        if parent:
            self.parent[id] = parent
        self.deps[id] = list(deps)
        return self.issues[id]

    def task(self, id, assignee="ann", **kw):
        return self.add(id, "task", assignee=assignee, parent="E1", **kw)

    def comment(self, id, author, text):
        self.issues[id]["comments"].append({"id": len(self.issues[id]["comments"]) + 1,
                                            "author": author, "text": text})

    def view(self, id):
        i = copy.deepcopy(self.issues[id])
        i["dependencies"] = [dict(id=d, status=self.issues[d]["status"], dependency_type=t)
                             for d, t in self.deps.get(id, [])]
        if id in self.parent:
            i["parent"] = self.parent[id]
            i["dependencies"].append(dict(id=self.parent[id], status="open", dependency_type="parent-child"))
        i["dependents"] = [dict(id=c, status=self.issues[c]["status"], dependency_type="parent-child")
                           for c, p in self.parent.items() if p == id]
        return i

    # ---- injected callables ----------------------------------------------
    def br(self, *args, json=True):
        self.calls.append(("br", args))
        cmd = args[0]
        if cmd == "dep" and args[1] == "add":
            self.deps.setdefault(args[2], []).append((args[3], "blocks"))
            return None
        if cmd == "show":
            if args[1] not in self.issues:
                raise RuntimeError("not found")
            return [self.view(args[1])]
        if cmd == "list":
            a = list(args[1:])
            opt = {a[i]: a[i + 1] for i in range(0, len(a) - 1) if a[i].startswith("--")}
            out = [i for i in self.issues.values()
                   if (not opt.get("--type") or i["issue_type"] == opt["--type"])
                   and (not opt.get("--status") or i["status"] == opt["--status"])
                   and (not opt.get("--label") or opt["--label"] in i["labels"])]
            return {"issues": [copy.deepcopy(i) for i in out]}
        if cmd == "create":
            check_flags("create", args, CREATE_FLAGS)
            self.created.append(list(args))
            self.n += 1
            gid = f"G{self.n}"
            a = list(args)
            opt = {a[i]: a[i + 1] for i in range(2, len(a) - 1) if a[i].startswith("--")}
            self.add(gid, opt.get("--type", "task"), assignee=opt.get("--assignee"),
                     parent=opt.get("--parent"), labels=opt.get("--labels", "").split(","))
            self.issues[gid]["title"] = a[1]
            self.issues[gid]["description"] = opt.get("--description", "")
            return [self.view(gid)]
        if cmd == "update":
            check_flags("update", args, UPDATE_FLAGS)
            a = list(args)
            for tok in a[2:]:
                if tok.startswith("--design="):
                    self.issues[a[1]]["design"] = tok[len("--design="):]
            if "--assignee" in a:
                self.issues[a[1]]["assignee"] = a[a.index("--assignee") + 1]
            if "--status" in a:
                self.issues[a[1]]["status"] = a[a.index("--status") + 1]
            labels = self.issues[a[1]]["labels"]
            if "--remove-label" in a and a[a.index("--remove-label") + 1] in labels:
                labels.remove(a[a.index("--remove-label") + 1])
            if "--add-label" in a and a[a.index("--add-label") + 1] not in labels:
                labels.append(a[a.index("--add-label") + 1])
            return None
        if cmd == "close":
            self.issues[args[1]].update(status="closed", close_reason=args[args.index("--reason") + 1])
            return None
        if cmd == "comments" and args[1] == "add":
            self.comment(args[2], args[args.index("--actor") + 1] if "--actor" in args else "?",
                         args[args.index("--message") + 1])
            return None
        raise AssertionError(f"unexpected br call {args}")

    def dispatch(self, task_id, action=None, dry_run=False):
        self.calls.append(("dispatch", task_id, action, dry_run))
        if dry_run:
            return {"ok": True, "returncode": 0, "stdout": "plan", "stderr": ""}
        if self.refuse:
            return self.refuse.pop(0)
        t = self.issues[task_id]
        did = self.stamp()
        self.comment(task_id, "pm", f"dispatch {action or 'start'} → {t['assignee']}:x. dispatch_id={did}.")
        log = self.meta / ".claude" / "dispatch-logs" / f"{did}-{t['assignee']}-{task_id}.log"
        log.write_text("")
        (log.with_suffix(".meta.json")).write_text(json.dumps(
            dict(dispatch_id=did, worker=t["assignee"], task_id=task_id, log=str(log))))
        if t["status"] == "open":
            t["status"] = "in_progress"
        plan = self.plans.get(task_id)
        if plan:
            delay, fn = plan.pop(0)
            self.events.append((self.t + delay, task_id, fn))
        return {"ok": True, "returncode": 0, "dispatch_id": did, "stdout": did, "stderr": ""}

    def stamp(self):
        import datetime as dt
        return dt.datetime.fromtimestamp(self.t, dt.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ") + f"-{self.n:04x}"

    def sleep(self, s):
        self.calls.append(("sleep", s))
        self.t += s
        due = [e for e in self.events if e[0] <= self.t]
        self.events = [e for e in self.events if e[0] > self.t]
        for _, tid, fn in due:
            fn(self, tid)
            for p in (self.meta / ".claude" / "dispatch-logs").glob(f"*-{tid}.log"):
                p.write_text("worker output\n")        # worker exited

    def now(self):
        return self.t

    def log(self, event, data):
        self.logs.append((event, data))

    def ctx(self, **kw):
        from campaign.types import Ctx
        budget = {"poll_interval_s": 10, "task_timeout_s": 600, "capacity_backoff_s": 5,
                  "capacity_backoff_max_s": 20, "capacity_max_wait_s": 100, **kw.pop("budget", {})}
        return Ctx(meta_repo=self.meta, campaign_id="c1", campaign_dir=self.camp, budget=budget,
                   br=self.br, dispatch=self.dispatch, log=self.log, sleep=self.sleep, now=self.now, **kw)

    # ---- canned worker outcomes ------------------------------------------
    @staticmethod
    def ready(delay=30):
        return (delay, lambda w, tid: w.issues[tid].update(status="ready_for_merge"))

    @staticmethod
    def blocked(text, delay=30):
        def fn(w, tid):
            w.comment(tid, w.issues[tid]["assignee"], text)
            w.issues[tid]["status"] = "blocked"
        return (delay, fn)

    def dispatched(self):
        return [c[1] for c in self.calls if c[0] == "dispatch" and not c[3]]
