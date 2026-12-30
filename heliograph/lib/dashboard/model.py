"""Read-only view of a project. Every loader records failures in `errors` instead of raising."""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from campaign import config, guide, store
from ledger import default_dir


DISPATCH_ID = re.compile(r"\d{4}-\d\d-\d\dT\d{6}Z-[0-9a-f]+")


# the mark run_worker.sh writes for a wait that ends by itself
TIMED_WAIT = re.compile(r"waiting for budget until (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
# minor choice: how long past its end a timed mark may linger before it is taken for a dead worker's
WAIT_GRACE_S = 60


def clean(text) -> str:
    """Text safe to encode: a lone surrogate from a project file becomes "?"."""
    return str(text).encode("utf-8", "replace").decode()


def tidy(v):
    """Loaded project data with string keys (YAML makes dates of date-like keys) and encodable text."""
    if isinstance(v, str):
        return clean(v)
    if isinstance(v, dict):
        return {clean(k): tidy(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [tidy(x) for x in v]
    return v


class Mirror:
    """A private copy of .beads for br to read.

    br must import a newer issues.jsonl (after a git pull) as `campaign todo` does, but importing rewrites the
    database, and reading must not change the project. Minor choice: import into a throwaway copy, taken again only
    when a source file changes.
    """
    FILES = ("*.db", "*.db-wal", "*.jsonl", "*.json", "*.yaml")

    def __init__(self, meta: Path):
        self.src = Path(meta) / ".beads"
        self.dir: Path | None = None
        self.seen = None
        self.lock = threading.Lock()

    def sync(self) -> Path:
        files = sorted(f for pat in self.FILES for f in self.src.glob(pat) if f.is_file())
        sig = [(f.name, s.st_mtime_ns, s.st_size) for f in files for s in [f.stat()]]
        if self.dir is None or not self.dir.is_dir():     # a tmp cleaner may take it from a long-running server
            self.dir = Path(tempfile.mkdtemp(prefix="heliograph-dashboard-"))
            self.seen = None
        if sig != self.seen or not all((self.dir / ".beads" / f.name).exists() for f in files):
            shutil.rmtree(self.dir / ".beads", ignore_errors=True)
            (self.dir / ".beads").mkdir()
            for f in files:
                shutil.copy2(f, self.dir / ".beads" / f.name)
            self.seen = sig
        return self.dir

    def close(self) -> None:
        with self.lock:
            if self.dir is not None:
                shutil.rmtree(self.dir, ignore_errors=True)
                self.dir = self.seen = None


_mirrors: dict[str, Mirror] = {}


@atexit.register
def close_mirrors() -> None:
    for m in list(_mirrors.values()):
        m.close()


def make_br(meta: Path):
    mirror = _mirrors.setdefault(str(meta), Mirror(meta))

    def br(*args, json: bool = True):  # noqa: A002
        cmd = ["br", *map(str, args), "--no-auto-flush"] + (["--json"] if json else [])
        env = {**os.environ, "RUST_LOG": "error"}
        env.pop("BEADS_DIR", None)   # it would point br back at the project
        env.pop("BEADS_DB", None)
        with mirror.lock:
            # without a .beads directory, run in the project so br reports it
            cwd = mirror.sync() if mirror.src.is_dir() else meta
            p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=60, env=env)
        if p.returncode != 0:
            raise RuntimeError(f"br {args[0]} failed: {p.stderr.strip()[:300]}")
        if not json:
            return p.stdout
        return __import__("json").loads(p.stdout) if p.stdout.strip() else None
    return br


class Project:
    def __init__(self, meta: Path, br=None, gh=None):
        self.meta = Path(meta)
        self.gh = gh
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

    def deleted(self) -> dict[str, dict]:
        """Tombstoned issues: br does not list them, but their ids are still quoted and need a page."""
        def load():
            f = self.meta / ".beads" / "issues.jsonl"
            out = {}
            for line in f.read_text(errors="replace").splitlines() if f.exists() else []:
                if "tombstone" in line:
                    d = json.loads(line)
                    if d.get("status") == "tombstone":
                        out[clean(d["id"])] = tidy(d)
            return out
        return self._try("deleted issues", load, {})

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
        # `run-epic` records under epic-<id>/ are campaigns too (the driver uses that name as the campaign id)
        runs = self._try("fix runs", lambda: sorted(p.name for p in root.glob("epic-*") if p.is_dir()), [])
        # a campaign that lost its campaign.yaml is still listed and has a page (store.list_ids skips it)
        lost = self._try("damaged campaigns", lambda: [p.name for p in root.glob("c-*") if not (p / "campaign.yaml").exists()
                         and ((p / "state.json").exists() or (p / "decisions.jsonl").exists())], [])
        for cid in sorted(self._try("campaigns", lambda: store.list_ids(root), []) + lost) + runs:
            run = cid in runs
            # a run has no campaign.yaml: its one epic is in the directory name
            camp = ({"items": [{"epic": cid[len("epic-"):]}]} if run else
                    self._try(f"{cid}/campaign", lambda: tidy(store.load_campaign(root / cid)), {}))
            state = self._try(f"{cid}/state", lambda: tidy(store.load_state(root / cid)), {})
            if isinstance(camp, dict) and not isinstance(camp.get("items", []), list):
                self.errors.append(f"{cid}/campaign: items is not a list")
                camp = {**camp, "items": []}
            log = root / cid / "decisions.jsonl"
            out[clean(cid)] = {"run": run, "campaign": camp if isinstance(camp, dict) else {}, "state": state if isinstance(state, dict) else {},
                        # last 50 lines only, so a long campaign stays readable (minor choice)
                        "decisions": self._try(f"{cid}/decisions", lambda: log.read_text(errors="replace").splitlines()[-50:]
                                               if log.exists() else [], [])}
        return out

    def identities(self) -> dict[str, str]:
        out = {}
        for d in sorted((self.meta / ".claude" / "agents").glob("*/")):
            f = d / "identity.md"
            out[clean(d.name)] = self._try(f"{d.name}/identity.md", lambda: f.read_text(errors="replace")
                                    if f.exists() else "no identity.md", "")
        return out

    def dispatches(self) -> dict[str, dict]:
        out = {}
        for f in sorted((self.meta / ".claude" / "dispatch-logs").glob("*.meta.json")):
            d = self._try(f.name, lambda: tidy(json.loads(f.read_text())), None)
            if isinstance(d, dict):
                # file name is <dispatch_id>-<worker>-<task>; the id is the first 4 dash fields (date + hex)
                did = d.get("dispatch_id") or "-".join(f.name.split("-")[:4])
                out[clean(did)] = d
        # a log or .waiting mark without a meta file still names a dispatch, which needs a page
        logs = self.meta / ".claude" / "dispatch-logs"
        for f in sorted(logs.glob("*")):
            did = "-".join(f.name.split("-")[:4])
            if DISPATCH_ID.fullmatch(did):
                out.setdefault(did, {"dispatch_id": did, "files": clean(f.name)})
        return out

    def mentions(self) -> dict[str, list[str]]:
        """Dispatch ids quoted in beads, campaign files or identities, each with where. Their logs may be gone,
        but an id shown on a page still needs a page."""
        out: dict[str, list[str]] = {}

        def add(where: str, text: str) -> None:
            for did in DISPATCH_ID.findall(text):
                if where not in out.setdefault(did, []):
                    out[did].append(where)

        def beads():
            f = self.meta / ".beads" / "issues.jsonl"
            for line in f.read_text(errors="replace").splitlines() if f.exists() else []:
                found = DISPATCH_ID.search(line)
                if found:
                    add(clean(json.loads(line).get("id")), line)
        self._try("beads mentions", beads, None)
        files = [*self.campaigns_root().glob("*/campaign.yaml"), *self.campaigns_root().glob("*/state.json"),
                 *self.campaigns_root().glob("*/decisions.jsonl"), *(self.meta / ".claude" / "agents").glob("*/identity.md")]
        for f in files:
            self._try(f.name, lambda: add(clean(f.parent.name), f.read_text(errors="replace")), None)
        return out

    def todo(self) -> list[dict]:
        """Same items, same order and fields as `campaign todo --json`."""
        def load():
            cfg = config.load(self.meta)
            root = self.campaigns_root()
            for cid in store.list_ids(root) if root.is_dir() else []:
                why = store.unreadable(root / cid)
                if why:
                    self.errors.append(f"{cid}: this campaign cannot be read and is left out of Todo ({why})")
            t = guide.build_todo(self.campaigns_root(), self.meta, self.br, self.gh, cfg["continuation"]["gate_assignee"],
                                 guide.scope_initiatives(self.meta, cfg), cfg["retry_parked"])
            return [{**i.to_dict(), "section": sec} for sec, its in
                    (("needs", t.needs), ("stopped", t.stopped), ("earlier", t.old)) for i in its]
        return tidy(self._try("todo", load, []) + self.waiting())

    def waiting(self) -> list[dict]:
        """Workers stopped out of budget: run_worker.sh leaves <log>.result.waiting until the owner deletes it.

        It also leaves one while it sleeps before resuming by itself; that one is not waiting on the owner, so it
        is not listed (minor choice).
        """
        out = []

        def resumes_by_itself(f: Path) -> bool:
            m = TIMED_WAIT.match(f.read_text(errors="replace"))
            return bool(m) and datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").timestamp() + WAIT_GRACE_S > time.time()

        for f in sorted((self.meta / ".claude" / "dispatch-logs").glob("*.waiting")):
            if self._try(f.name, lambda: resumes_by_itself(f), False):
                continue
            did = "-".join(f.name.split("-")[:4])
            out.append({"section": "needs", "kind": "waiting", "ref": did, "title": f"worker out of budget: {f.name}",
                        "unblocks": 0, "steps": [f"delete .claude/dispatch-logs/{f.name} to let it run again"]})
        return out

    def usage(self) -> str:
        """One line from the shared ledger, read without its lock so nothing is created or rewritten."""
        def load():
            d = default_dir()
            if not d or not (d / "ledger.json").exists():
                return "usage: no reading"
            led = json.loads((d / "ledger.json").read_text())
            r = led.get("reading") or {}
            until = float(led.get("busy_until") or 0)
            busy = f", busy until {datetime.fromtimestamp(until):%a %d %b %H:%M}" if until > time.time() else ""
            return (f"5h {(r.get('five_hour') or 0):.0%}, week {(r.get('seven_day') or 0):.0%}, "
                    f"live leases {len(led.get('leases') or {})}{busy}")
        return self._try("usage ledger", load, "usage: unreadable")

    def snapshot(self) -> dict:
        s = {"issues": self.issues(), "campaigns": self.campaigns(), "identities": sorted(self.identities()),
             "dispatches": self.dispatches(), "todo": self.todo()}
        return {**s, "errors": self.errors}
