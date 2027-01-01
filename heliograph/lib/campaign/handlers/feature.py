"""`feature` handler (designs/qa-loop/qa-loop.md). Charter step here; rounds and final integration in feature_loop.py.

The researcher task of the epic drafts features/<epic-id>/charter.yaml and protected/ in the meta repo. The handler
validates them, files `gate:charter` with their hashes and parks (retry) until it is closed. `approved:` records the
hashes in features/<epic-id>/state.json and creates branch feature/<epic-id> from main in each repo;
`revise: <text>` re-dispatches the researcher once. A later change to any hashed file parks the epic.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[2]  # heliograph/lib, the dir holding the `sandbox` package
if str(LIB) not in sys.path:  # pragma: no cover - import convenience
    sys.path.insert(0, str(LIB))

from .. import charter as fc  # noqa: E402
from ..types import Ctx, Result  # noqa: E402
from . import build  # noqa: E402,F401
from .build import _Build, _Exit, _one  # noqa: E402
from . import experiment  # noqa: E402
from .experiment import CHARTER_GATE, _Charter  # noqa: E402

_HASHES = re.compile(r"^Charter hashes: (\{.*\})$", re.M)


class _Feature(_Charter):
    """Reuses the experiment charter stage's gate / revise flow; the files live in the meta repo, not a lab."""

    def __init__(self, epic_id: str, ctx: Ctx):
        _Build.__init__(self, epic_id, ctx)
        self.awaiting_ok = False  # the driver would not re-run a `done` epic when its gate closes: park instead
        self.approved_gate = None
        self.dir = Path(ctx.meta_repo) / "features" / epic_id

    def subject(self) -> str:
        return f"feature {self.epic_id}"

    def charter_ready(self) -> bool:
        return False  # the gate is mandatory, even for a hand-written charter

    def revision_sent(self, t: dict, g: dict) -> bool:
        # e.g. resumed after a timeout, or after the revised draft failed validation and was fixed
        return any(f"gate {g['id']} closed:" in (c.get("text") or "") for c in self.comments(t))

    def file_gate(self) -> dict:
        try:
            doc = fc.validate(self.dir, self.ctx.meta_repo)
            hashes = fc.hashes(self.dir, self.ctx.meta_repo)
            if not doc.get("coverage"):  # required of new charters only; approved ones keep running
                raise fc.CharterError("no coverage table (every in-scope design item: a case, or "
                                      f"'{fc.NOT_BUILT}')")
        except fc.CharterError as e:
            raise self.park(f"feature {self.epic_id} cannot start: invalid charter: {e}", kind="review") from e
        slug = next((l.split(":", 1)[1] for l in self.epic.get("labels") or [] if l.startswith("initiative:")), "unknown")
        cases = "\n".join(f"- {c['id']}: {c['behaviour']}" for c in doc["acceptance"])
        repos = ", ".join(f"{n} ({', '.join(fc.profiles(s))})" for n, s in doc["repos"].items())
        coverage = "\n".join(f"| {i['n']} | {fc.cell(i['item'])} | {', '.join(i['cases']) or fc.NOT_BUILT} |"
                             for i in fc.items(doc))
        real = ", ".join(f"{r} ({p})" for r, p in fc.real_profiles(doc).items()) or "none"
        limits = "; ".join(f"{m['name']} {m['max']}" + (" on real data" if m.get("measured_on") else "")
                           for m in doc.get("metrics", []) if m.get("max")) or "none"
        desc = (f"## What's being approved\n\nFeature charter in features/{self.epic_id}/ "
                f"(charter.yaml and protected/), and the sandbox config on main of each repo.\n\n"
                f"Goal: {doc['goal'].strip()}\n\nRepos (sandbox profile): {repos}\nStop: {doc['stop']}\n"
                f"Real data: {real}\nSpeed limits: {limits}\nAcceptance:\n{cases}\n\n"
                f"Coverage (every in-scope design item):\n\n| # | Design item | Case |\n|---|---|---|\n{coverage}\n\nCharter hashes: {json.dumps(hashes, sort_keys=True)}\n\n"
                f"## How to respond\n\nClose this task with --reason \"approved: ...\" to start building, "
                f"or \"revise: <what to change>\" for one revision.")
        args = ["create", f"Gate: charter — {self.epic_id}", "--type", "gate", "--priority", "1",
                "--assignee", self.cfg["gate_assignee"], "--labels", f"{CHARTER_GATE},initiative:{slug}",
                "--parent", self.epic_id, "--description", desc]
        if self.pm:
            args += ["--actor", self.pm]
        g = _one(self.br(*args))
        self.log("gate_filed", gate=g.get("id"), kind="charter")
        return g

    def check_hashes(self) -> dict:
        """The approved charter, unchanged since the gate was filed; parks otherwise."""
        m = _HASHES.search(_one(self.br("show", self.approved_gate)).get("description") or "")
        if not m:
            raise self.park(f"{self.approved_gate} records no charter hashes (not filed by the handler): "
                            f"remove its {CHARTER_GATE} label and resume")
        approved = json.loads(m.group(1))
        try:
            now = fc.hashes(self.dir, self.ctx.meta_repo)
        except fc.CharterError as e:
            raise self.park(f"charter changed since {self.approved_gate} was approved: {e}") from e
        changed = sorted(k for k in approved.keys() | now.keys() if approved.get(k) != now.get(k))
        if changed:
            raise self.park(f"charter changed since {self.approved_gate} was approved: {', '.join(changed)}. "
                            f"Restore it, or remove that gate's {CHARTER_GATE} label and resume to approve again")
        return approved

    def record(self, approved: dict) -> None:
        path = self.dir / "state.json"
        try:
            state = json.loads(path.read_text()) if path.exists() else {}
        except ValueError as e:
            raise self.park(f"unreadable {path}: {e}") from e
        state["charter"] = {"gate": self.approved_gate, "hashes": approved}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        tmp.replace(path)

    def create_branches(self) -> list[str]:
        """feature/<epic-id> from main in each repo; an existing branch is left where it is."""
        name, made = f"feature/{self.epic_id}", []
        for repo in fc.validate(self.dir, self.ctx.meta_repo)["repos"]:
            git = ["git", "-C", str(Path(self.ctx.meta_repo) / repo)]
            if subprocess.run([*git, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                              capture_output=True).returncode != 0:
                p = subprocess.run([*git, "branch", "--no-track", name, "refs/heads/main"],
                                   capture_output=True, text=True)
                if p.returncode != 0:
                    raise self.park(f"could not create {name} in {repo}: {p.stderr.strip()}")
            made.append(f"branch:{repo}:{name}")
        return made

    def already_closed(self) -> Result:
        """A closed epic is finished: touch nothing (main has moved on since the charter's hashes were approved)."""
        try:
            loop = json.loads((self.dir / "state.json").read_text()).get("loop") or {}
        except (OSError, ValueError):
            loop = {}
        arts = [f"pr:{u}" for u in (loop.get("prs") or {}).values()]
        if loop.get("gate"):
            arts += [f"gate:{loop['gate']}", f"base:feature/{self.epic_id}"]
        return Result("done", f"epic {self.epic_id} already closed", None, arts, self.cost())

    def run(self) -> Result:
        if _one(self.br("show", self.epic_id)).get("status") == "closed":
            return self.already_closed()
        res = self.execute()
        if res is not None:
            return res
        try:
            approved = self.check_hashes()
            if self.ctx.dry_run:
                return Result("done", f"dry run: charter of {self.epic_id} is approved and unchanged")
            self.record(approved)
            self.artifacts = self.create_branches()
            from .feature_loop import Loop  # late: it loads the QA and sandbox code
            return Loop(self, approved).run()
        except _Exit as e:
            return e.result
        except fc.CharterError as e:
            return self.park(f"invalid charter for {self.epic_id}: {e}", kind="review").result


def run_charter_stage(epic_id: str, ctx: Ctx) -> Result:
    """`#charter` stage node. pull adds none for a feature epic, but campaigns drafted before that hold one:
    it does nothing, and the epic node runs the charter step. Other epics are experiments."""
    if "kind:feature" in (_one(ctx.br("show", epic_id)).get("labels") or []):
        return Result("done", f"{epic_id} is a feature: its charter is drafted and approved in the epic step")
    return experiment.run_charter(epic_id, ctx)


def run(epic_id: str, ctx: Ctx) -> Result:
    return _Feature(epic_id, ctx).run()
