"""A tiny in-memory stand-in for `br` covering the commands the campaign layer uses."""
from __future__ import annotations

import copy


class FakeBeads:
    def __init__(self, issues: list[dict] | None = None):
        self.issues = {i["id"]: {"status": "open", "labels": [], "comments": [], "dependent_count": 0,
                                 "description": "", **copy.deepcopy(i)} for i in (issues or [])}
        self.calls: list[tuple] = []
        self.deps: list[tuple[str, str, str]] = []   # (issue, depends_on, type)
        self.n = 0

    def epic(self, id, title="t", labels=(), status="open", description="", unblocks=0):
        self.issues[id] = {"id": id, "title": title, "issue_type": "epic", "status": status,
                           "labels": list(labels), "comments": [], "description": description,
                           "dependent_count": unblocks}
        return self

    def depends(self, a, b, type="blocks"):
        self.deps.append((a, b, type))
        return self

    def child(self, task, epic, status="open"):
        self.issues[task] = {"id": task, "title": task, "issue_type": "task", "status": status, "labels": [],
                             "comments": [], "description": "", "dependent_count": 0}
        return self.depends(task, epic, "parent-child")

    def close(self, id, text):
        self.issues[id]["status"] = "closed"
        self.issues[id]["comments"].append({"text": text})

    def __call__(self, *args, json=True):
        self.calls.append(args)
        cmd = args[0]
        if cmd == "list":
            want = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
            typ = args[args.index("--type") + 1] if "--type" in args else None
            st = args[args.index("--status") + 1] if "--status" in args else None
            return {"issues": [copy.deepcopy(i) for i in self.issues.values()
                               if all(w in i["labels"] for w in want)
                               and (typ is None or i["issue_type"] == typ) and (st is None or i["status"] == st)]}
        if cmd == "ready":
            want = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
            typ = args[args.index("--type") + 1] if "--type" in args else None
            return [copy.deepcopy(i) for i in self.issues.values()
                    if i["status"] == "open" and all(w in i["labels"] for w in want)
                    and (typ is None or i["issue_type"] == typ)]
        if cmd == "show":
            out = copy.deepcopy(self.issues[args[1]])
            ref = lambda i, t: {"id": i, "dependency_type": t, "status": self.issues[i]["status"]}  # noqa: E731
            out["dependencies"] = [ref(b, t) for a, b, t in self.deps if a == args[1]]
            out["dependents"] = [ref(a, t) for a, b, t in self.deps if b == args[1]]
            return [out]
        if cmd == "create":
            self.n += 1
            iid = f"g-{self.n}"
            labels = args[args.index("--labels") + 1].split(",") if "--labels" in args else []
            self.issues[iid] = {"id": iid, "title": args[1], "issue_type": args[args.index("--type") + 1],
                                "status": "open", "labels": labels, "comments": [], "description": "",
                                "dependent_count": 0}
            return copy.deepcopy(self.issues[iid])
        if cmd == "comments" and args[1] == "add":
            self.issues[args[2]]["comments"].append({"text": args[args.index("--message") + 1]})
            return ""
        if cmd == "label":
            labels = self.issues[args[2]]["labels"]
            if args[1] == "add":
                labels.append(args[args.index("-l") + 1])
            elif args[args.index("-l") + 1] in labels:
                labels.remove(args[args.index("-l") + 1])
            return ""
        if cmd == "close":
            # like br: refused while the issue or a parent has an open blocker, or an epic has open children
            i = args[1]
            chain = [i] + [b for a, b, t in self.deps if a == i and t == "parent-child"]
            if "--force" not in args and any(a in chain and t != "parent-child" and self.issues[b]["status"] != "closed" for a, b, t in self.deps) \
                    or "--force" not in args and any(b == i and t == "parent-child" and self.issues[a]["status"] != "closed" for a, b, t in self.deps):
                raise RuntimeError("br close: skipped, blocked")
            self.issues[i].update(status="closed", close_reason=args[args.index("--reason") + 1])
            return ""
        if cmd == "reopen":
            self.issues[args[1]]["status"] = "open"
            self.issues[args[1]].pop("close_reason", None)
            return ""
        if cmd == "update":
            self.issues[args[1]]["description"] = args[args.index("--description") + 1]
            return ""
        raise AssertionError(f"unexpected br call {args}")
