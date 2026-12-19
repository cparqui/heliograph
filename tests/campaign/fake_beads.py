"""A tiny in-memory stand-in for `br` covering the commands the campaign layer uses."""
from __future__ import annotations

import copy


class FakeBeads:
    def __init__(self, issues: list[dict] | None = None):
        self.issues = {i["id"]: {"status": "open", "labels": [], "comments": [], "dependent_count": 0,
                                 "description": "", **copy.deepcopy(i)} for i in (issues or [])}
        self.calls: list[tuple] = []
        self.n = 0

    def epic(self, id, title="t", labels=(), status="open", description="", unblocks=0):
        self.issues[id] = {"id": id, "title": title, "issue_type": "epic", "status": status,
                           "labels": list(labels), "comments": [], "description": description,
                           "dependent_count": unblocks}
        return self

    def close(self, id, text):
        self.issues[id]["status"] = "closed"
        self.issues[id]["comments"].append({"text": text})

    def __call__(self, *args, json=True):
        self.calls.append(args)
        cmd = args[0]
        if cmd == "ready":
            want = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
            typ = args[args.index("--type") + 1] if "--type" in args else None
            return [copy.deepcopy(i) for i in self.issues.values()
                    if i["status"] == "open" and all(w in i["labels"] for w in want)
                    and (typ is None or i["issue_type"] == typ)]
        if cmd == "show":
            return [copy.deepcopy(self.issues[args[1]])]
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
        raise AssertionError(f"unexpected br call {args}")
