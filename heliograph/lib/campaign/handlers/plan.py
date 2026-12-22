"""`plan` stage handler: an architect drafts the plan for a `needs:plan` epic and files its child epics.

Flow (campaign stage node `<epic>#plan`, kind and stage `plan`):

  1. one task under the epic, labelled role:architect + phase:plan, assigned to the architect identity
     (budget/config `plan_identity`, default: first identity whose roles.yaml has architect), is created once
     and dispatched like a build task (this module reuses the build handler's machinery);
  2. the architect writes designs/<initiative>/<epic>-plan.md and files child epics labelled `plan:<epic>`
     (load-bearing questions go out as QUESTION: comments, the blocked flow);
  3. on ready_for_merge the handler files `gate:plan` (plan path, child epics with estimated cost, total work)
     and returns Result(awaiting=<gate>);
  4. gate closed `approved: ...` -> `approve()`: needs:plan off the epic, plan:approved on; the driver then
     appends the child epics to the running campaign (see driver.py / store.extend_campaign);
     `revise: <text>` -> the architect is re-dispatched once with the text.

Outside a campaign nothing is extended: the next pull picks the children up.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..driver import gate_verdict
from ..epic import candidate
from ..types import Ctx, Result
from .build import _Build, _Exit, _issues, _label, _natkey, _one, _roles_of

PLAN_GATE = "gate:plan"
ARCHITECT_LABEL = "role:architect"
PHASE_LABEL = "phase:plan"
READY = {"ready_for_merge", "closed"}


# ---------------------------------------------------------------------------
# Helpers shared with the driver
# ---------------------------------------------------------------------------
def plan_label(epic_id: str) -> str:
    return f"plan:{epic_id}"


def plan_path(epic: dict) -> str:
    slug = _label(epic, "initiative") or "unknown"
    return f"designs/{slug}/{epic['id']}-plan.md"


def child_epics(br: Callable[..., Any], epic_id: str, known: list[dict] | None = None) -> list[dict]:
    """Child epics of a planned epic: labelled `plan:<epic>` or parent-child epic dependents. Full issues, any status."""
    ids: list[str] = []
    for i in _issues(br("list", "--type", "epic", "--label", plan_label(epic_id), "--all", "--limit", "0")):
        ids.append(i["id"])
    for t in known or []:
        if t.get("issue_type") == "epic":
            ids.append(t["id"])
    out = []
    for iid in sorted(dict.fromkeys(ids), key=_natkey):
        full = _one(br("show", iid))
        if full:
            out.append(full)
    return out


def approve(br: Callable[..., Any], epic_id: str, actor: str | None = None) -> None:
    """needs:plan -> plan:approved on the epic (idempotent)."""
    args = ["update", epic_id, "--remove-label", "needs:plan", "--add-label", "plan:approved"]
    if actor:
        args += ["--actor", actor]
    br(*args, json=False)


def identities_with(meta_repo: Path, role: str) -> list[str]:
    """Identities under .claude/agents/ whose roles.yaml holds `role`, sorted by name."""
    root = Path(meta_repo) / ".claude" / "agents"
    return [d.name for d in sorted(root.iterdir()) if d.is_dir() and role in _roles_of(Path(meta_repo), d.name)] \
        if root.is_dir() else []


def assign_children(br: Callable[..., Any], meta_repo: Path, epic_id: str, known: list[dict] | None = None,
                    actor: str | None = None, log: Callable[..., Any] | None = None) -> list[tuple[str, str, str]]:
    """Give every unassigned role:engineer / role:integrator task of the child epics an identity holding that role.

    Engineers go round-robin across all children (sibling epics get different identities while more than one
    exists); integrators likewise but may repeat. Assigned and closed tasks are untouched, so it is idempotent.
    Returns [(task, role, identity)] for the assignments made.
    """
    pools = {r: identities_with(meta_repo, r) for r in ("engineer", "integrator")}
    nxt = {"engineer": 0, "integrator": 0}
    done: list[tuple[str, str, str]] = []
    for kid in child_epics(br, epic_id, known):
        if kid.get("status") == "closed":
            continue
        ids = [d["id"] for d in kid.get("dependents") or [] if d.get("dependency_type") == "parent-child"]
        for tid in sorted(ids, key=_natkey):
            t = _one(br("show", tid))
            if not t or t.get("status") == "closed" or t.get("issue_type") in ("gate", "epic") or t.get("assignee"):
                continue
            labels = t.get("labels") or []
            for role in ("engineer", "integrator"):
                if f"role:{role}" not in labels:
                    continue
                pool = pools[role]
                if not pool:
                    if log:
                        log("assign_skipped", task=tid, role=role, reason=f"no identity holds {role}")
                    break
                who = pool[nxt[role] % len(pool)]
                nxt[role] += 1
                br("update", tid, "--assignee", who, *(["--actor", actor] if actor else []), json=False)
                done.append((tid, role, who))
                if log:
                    log("task_assigned", task=tid, child=kid["id"], role=role, identity=who)
                break
    return done


def close_umbrella(br: Callable[..., Any], epic_id: str, actor: str | None = None) -> None:
    args = ["close", epic_id, "--reason", "all child epics closed"] + (["--actor", actor] if actor else [])
    try:
        br(*args, json=False)
    except Exception:  # noqa: BLE001 - the epic stays open; the next evaluation retries
        pass


def umbrella_result(br: Callable[..., Any], epic: dict, actor: str | None = None) -> Result | None:
    """A kind:build epic with no tasks of its own but child epics is done when every child is closed.

    None if the epic has no child epics (a normal build epic). While children are open the Result is `done` with
    `child:<id>` artifacts and no awaiting gate: dependents stay unsatisfied until the epic is closed, which the
    driver does once the children are closed.
    """
    kids = child_epics(br, epic["id"], None)
    if not kids:
        return None
    open_kids = [k["id"] for k in kids if k.get("status") != "closed"]
    arts = [f"child:{k['id']}" for k in kids]
    if open_kids:
        return Result("done", f"umbrella {epic['id']}: waiting for {len(open_kids)} of {len(kids)} child epic(s): "
                      + ", ".join(open_kids), None, arts)
    close_umbrella(br, epic["id"], actor)
    return Result("done", f"umbrella {epic['id']}: all {len(kids)} child epic(s) closed", None, arts)


# ---------------------------------------------------------------------------
# The stage
# ---------------------------------------------------------------------------
class _Plan(_Build):
    def __init__(self, epic_id: str, ctx: Ctx):
        super().__init__(epic_id, ctx)
        self.weights = self.cfg.get("work_weights") or config.DEFAULTS["work_weights"]

    # -- outcomes ---------------------------------------------------------
    def awaiting(self, gate_id: str) -> _Exit:
        if self.ctx.awaiting_ok:
            return _Exit(Result("done", f"awaiting {PLAN_GATE} {gate_id}", None, [f"gate:{gate_id}"] + self.artifacts,
                                self.cost(), awaiting=gate_id))
        return self.park(f"awaiting {PLAN_GATE} {gate_id}", artifacts=[f"gate:{gate_id}"], retry=True)

    # -- lookups ----------------------------------------------------------
    def architect_identity(self) -> str | None:
        want = self.cfg.get("plan_identity")
        if want:
            return want
        root = Path(self.ctx.meta_repo) / ".claude" / "agents"
        for d in sorted(root.iterdir()) if root.is_dir() else []:
            if "architect" in _roles_of(Path(self.ctx.meta_repo), d.name):
                return d.name
        return None

    def architect_task(self) -> dict | None:
        ts = [t for t in self.tasks.values() if ARCHITECT_LABEL in (t.get("labels") or [])
              and PHASE_LABEL in (t.get("labels") or [])]
        return sorted(ts, key=lambda t: _natkey(t["id"]))[0] if ts else None

    def plan_gates(self) -> list[dict]:
        gs = [t for t in self.tasks.values() if t.get("issue_type") == "gate" and PLAN_GATE in (t.get("labels") or [])]
        return sorted(gs, key=lambda t: _natkey(t["id"]))

    # -- the architect task -----------------------------------------------
    def task_description(self) -> str:
        e = self.epic
        parts = [f"Plan epic {self.epic_id}: {e.get('title', '')}", "", (e.get("description") or "").strip()]
        roadmap = _label(e, "roadmap")
        if roadmap:
            parts += ["", f"Roadmap item: {roadmap}"]
        parts += ["", "## What to deliver",
                  f"1. Write `{plan_path(e)}` in the meta repo: context, constraints, approach, alternatives, acceptance.",
                  f"2. File CHILD EPICS under initiative `{_label(e, 'initiative') or '?'}`: `kind:build` (or `kind:experiment` where the "
                  f"plan calls for it), a `repo:` label, and the label `{plan_label(self.epic_id)}`. Each child gets exactly one engineer "
                  "task and one integrator task (heliograph allows one engineer task per epic: split work into epics), each with a "
                  "`--design=` definition of done. Order children with `br dep add`. Put a ```campaign``` cost block in each child's description.",
                  "Child tasks may be left unassigned: when the owner approves the plan the handler assigns each "
                  "role:engineer task an engineer identity and each role:integrator task an integrator identity "
                  "(label them `role:engineer` / `role:integrator`; do not guess identities).",
                  "3. Ask load-bearing questions as `QUESTION:` comments and set the task blocked.",
                  f"4. When done: `br update <task> --status ready_for_merge`. The handler then files {PLAN_GATE} for the owner."]
        return "\n".join(parts)

    def create_task(self) -> dict:
        who = self.architect_identity()
        if not who:
            raise self.park("no identity holds the architect role (set plan_identity or birth an architect)")
        slug = _label(self.epic, "initiative")
        labels = [ARCHITECT_LABEL, PHASE_LABEL] + ([f"initiative:{slug}"] if slug else []) \
            + [lb for lb in self.epic.get("labels") or [] if lb.startswith("repo:")]
        args = ["create", f"Plan: {self.epic.get('title', self.epic_id)}", "--type", "task", "--priority", "1",
                "--parent", self.epic_id, "--assignee", who, "--labels", ",".join(labels),
                "--description", self.task_description()]
        if self.pm:
            args += ["--actor", self.pm]
        t = _one(self.br(*args))
        # br create has no --design; set it afterwards (= form: the text may start with a dash or quote)
        design = (f"Done when {plan_path(self.epic)} exists and every child epic carries label "
                  f"{plan_label(self.epic_id)}, a repo: label, an engineer and an integrator task with --design, and ordered deps.")
        self.br("update", t["id"], f"--design={design}", *(["--actor", self.pm] if self.pm else []), json=False)
        self.log("architect_task_created", task=t.get("id"), assignee=who)
        self.load()
        return self.tasks.get(t.get("id")) or t

    def draft(self, action: str | None) -> _Exit:
        t = self.architect_task() or self.create_task()
        if self.ctx.dry_run:
            raise _Exit(Result("done", f"dry run: would dispatch the architect task {t.get('id', '(new)')} "
                               f"({action or 'start'}) then file {PLAN_GATE}", None, [], self.cost()))
        if action == "revise" and t["status"] in READY:
            self.br("update", t["id"], "--status", "in_progress", *(["--actor", self.pm] if self.pm else []), json=False)
            t = self.reload_task(t["id"])
        if t["status"] not in READY:
            if not (t["status"] in ("in_progress", "blocked") and self.task_live(t["id"])):   # else our earlier worker still runs
                self.do_dispatch(t, action or ("start" if t["status"] == "open" else "resume"))
            self.wait_for(t["id"], READY)
        return self.file_gate()

    # -- the gate ---------------------------------------------------------
    def file_gate(self) -> _Exit:
        path = plan_path(self.epic)
        if not (Path(self.ctx.meta_repo) / path).is_file():
            raise self.park(f"architect finished but {path} does not exist in the meta repo")
        kids = [k for k in child_epics(self.br, self.epic_id, list(self.tasks.values())) if k.get("status") != "closed"]
        if not kids:
            raise self.park(f"architect finished but filed no child epics labelled {plan_label(self.epic_id)}")
        lines, total = [], 0.0
        for k in kids:
            c = candidate(k, self.weights)
            total += c.work
            lines.append(f"- {k['id']} — {k.get('title', '')} (kind:{c.kind or '?'}, est. work {c.work:g}"
                         + ("" if c.estimated else ", no estimate: default") + ")")
        slug = _label(self.epic, "initiative") or "unknown"
        labels = [PLAN_GATE, f"initiative:{slug}"] + [lb for lb in self.epic.get("labels") or [] if lb.startswith("repo:")]
        desc = (f"## What's being approved\n\nPlan for {self.epic_id}: `{path}` (meta repo)\n\n"
                f"Child epics ({len(kids)}), total estimated work {total:g}:\n\n" + "\n".join(lines) + "\n\n"
                f"## How to respond\n\nClose this task with --reason \"approved: ...\" to approve the plan and let the "
                f"child epics join the campaign, or \"revise: <what to change>\" for one revision.")
        args = ["create", f"Gate: plan — {self.epic.get('title', self.epic_id)}", "--type", "gate", "--priority", "1",
                "--assignee", self.cfg["gate_assignee"], "--labels", ",".join(labels), "--parent", self.epic_id,
                "--description", desc]
        if self.pm:
            args += ["--actor", self.pm]
        g = _one(self.br(*args))
        self.log("gate_filed", gate=g.get("id"), kind="plan", children=[k["id"] for k in kids], total_work=total)
        return self.awaiting(g.get("id"))

    # -- main -------------------------------------------------------------
    def execute(self) -> Result:
        try:
            self.check_control()
            self.load()
            if self.epic.get("status") == "closed":
                return Result("done", f"epic {self.epic_id} already closed", None, [], self.cost())
            labels = self.epic.get("labels") or []
            if "plan:approved" in labels and "needs:plan" not in labels:
                return Result("done", f"plan of {self.epic_id} already approved", None, [], self.cost())
            gates = self.plan_gates()
            if gates:
                g = gates[-1]
                state, text, _ = gate_verdict(self.br, g["id"])
                if state == "open":
                    raise self.awaiting(g["id"])
                if state == "approved":
                    # before approve(): a crash in between leaves needs:plan on, so the next run repeats this (idempotent)
                    assign_children(self.br, self.ctx.meta_repo, self.epic_id, list(self.tasks.values()), self.pm, self.log)
                    approve(self.br, self.epic_id, self.pm)
                    self.log("plan_approved", gate=g["id"])
                    return Result("done", f"plan of {self.epic_id} approved ({g['id']})", None, [f"gate:{g['id']}"], self.cost())
                if state in ("revise", "revise-closed"):
                    t = self.architect_task()
                    if t is None or self.revise_count(t) >= 1:
                        raise self.park(f"plan revision limit reached after {g['id']}: {text[:200]}")
                    self.br("comments", "add", t["id"], "--actor", self.pm or "campaign", "--message",
                            f"gate {g['id']}: {text}", json=False)
                    if g["id"] in self.gates_open:     # an open gate carrying a revise: comment is superseded by the next one
                        self.br("close", g["id"], "--reason", "revise: superseded, architect re-dispatched",
                                *(["--actor", self.pm] if self.pm else []), json=False)
                    self.log("plan_revise", gate=g["id"], text=text[:200])
                    raise self.draft("revise")
                raise self.park(f"{PLAN_GATE} {g['id']} closed without approved:/revise: ({text[:100] or 'no reason'})")
            raise self.draft(None)
        except _Exit as e:
            return e.result


def run(epic_id: str, ctx: Ctx) -> Result:
    return _Plan(epic_id, ctx).execute()
