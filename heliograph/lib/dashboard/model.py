"""Read-only view of a project. Every loader records failures in `errors` instead of raising."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from campaign import config, guide, store


def make_br(meta: Path):
    def br(*args, json: bool = True):  # noqa: A002
        # no auto flush/import: reading must not rewrite .beads
        cmd = ["br", *map(str, args), "--no-auto-flush", "--no-auto-import"] + (["--json"] if json else [])
        p = subprocess.run(cmd, cwd=meta, capture_output=True, text=True, timeout=60, env={**os.environ, "RUST_LOG": "error"})
        if p.returncode != 0:
            raise RuntimeError(f"br {args[0]} failed: {p.stderr.strip()[:300]}")
        if not json:
            return p.stdout
        return __import__("json").loads(p.stdout) if p.stdout.strip() else None
    return br


class Project:
    def __init__(self, meta: Path, br=None):
        self.meta = Path(meta)
        self.br = br or make_br(self.meta)
        self.errors: list[str] = []

    def _try(self, what, fn, default):
        try:
            return fn()
        except (Exception, SystemExit) as e:  # noqa: BLE001 - a broken file must not take the page down
            self.errors.append(f"{what}: {str(e)[:300]}")
            return default

    def issues(self) -> dict[str, dict]:
        def load():
            res = self.br("list", "--all", "--limit", "0")
            if isinstance(res, dict):
                res = res.get("issues") or []
            return {i["id"]: i for i in res or []}
        return self._try("beads", load, {})

    def issue(self, iid: str) -> dict | None:
        def load():
            res = self.br("show", iid)
            return res[0] if isinstance(res, list) else res
        return self._try(f"beads {iid}", load, None)

    def campaigns_root(self) -> Path:
        return self._try("campaign config", lambda: config.campaigns_root(self.meta, config.load(self.meta)),
                         self.meta / "campaigns")

    def campaigns(self) -> dict[str, dict]:
        root = self.campaigns_root()
        out = {}
        for cid in self._try("campaigns", lambda: store.list_ids(root), []):
            out[cid] = {"campaign": self._try(f"{cid}/campaign", lambda: store.load_campaign(root / cid), {}) or {},
                        "state": self._try(f"{cid}/state", lambda: store.load_state(root / cid), {}) or {}}
        return out

    def identities(self) -> dict[str, str]:
        out = {}
        for f in sorted((self.meta / ".claude" / "agents").glob("*/identity.md")):
            out[f.parent.name] = self._try(str(f.name), lambda: f.read_text(errors="replace"), "")
        return out

    def dispatches(self) -> dict[str, dict]:
        out = {}
        for f in sorted((self.meta / ".claude" / "dispatch-logs").glob("*.meta.json")):
            d = self._try(f.name, lambda: json.loads(f.read_text()), None)
            if isinstance(d, dict):
                # file name is <dispatch_id>-<worker>-<task>; the id is the first 4 dash fields (date + hex)
                did = d.get("dispatch_id") or "-".join(f.name.split("-")[:4])
                out[str(did)] = d
        return out

    def todo(self) -> list[dict]:
        """Same items, same order and fields as `campaign todo --json`."""
        def load():
            cfg = config.load(self.meta)
            t = guide.build_todo(self.campaigns_root(), self.meta, self.br, None, cfg["continuation"]["gate_assignee"],
                                 guide.scope_initiatives(self.meta, cfg), cfg["retry_parked"])
            return [{**i.to_dict(), "section": sec} for sec, its in
                    (("needs", t.needs), ("stopped", t.stopped), ("earlier", t.old)) for i in its]
        return self._try("todo", load, [])

    def snapshot(self) -> dict:
        s = {"issues": self.issues(), "campaigns": self.campaigns(), "identities": sorted(self.identities()),
             "dispatches": self.dispatches(), "todo": self.todo()}
        return {**s, "errors": self.errors}
