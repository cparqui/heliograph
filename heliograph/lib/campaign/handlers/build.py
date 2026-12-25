"""`build` handler of the campaign driver.

Drives an already-planned build epic (leaf tasks filed) unattended up to the
human ``gate:build-to-deploy``. It never merges, never pushes, never closes a
gate. See BUILD_HANDLER.md next to this file.
"""
from __future__ import annotations

import json as _json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..epic import branching
from ..types import Ctx, Result
from usage import BUDGET_WORDS, UsageHalt, UsageInterrupted

BUDGET_RESUME = "(budget resume)"       # in a dispatch audit comment: not counted against dispatch limits

DEFAULTS: dict[str, Any] = {
    "task_timeout_s": 7200,          # per-task wait for ready_for_merge/blocked
    "poll_interval_s": 30,
    "capacity_backoff_s": 30,        # first capacity retry delay (doubles)
    "capacity_backoff_max_s": 600,
    "capacity_max_wait_s": 7200,     # give up (park) after waiting this long
    "max_revisions": 1,              # automatic `--action revise` re-dispatches per task
    "max_integrator_dispatches": 4,
    "unmerged_deps": "park",         # "park" | "proceed": dep is ready_for_merge but not merged
    "gate_assignee": "tai",          # assignee of a gate:build-to-deploy we have to file
    "pm_identity": None,             # --pm / --actor; falls back to $HELIOGRAPH_AGENT_NAME
    "exit_grace_polls": 2,           # polls a task may stay un-transitioned after its worker exited
}

TERMINAL_OK = {"ready_for_merge", "closed"}
SKIP_STATUSES = {"closed", "ready_for_merge", "deferred", "tombstone"}
BLOCKING_DEP_TYPES = {"blocks", "conditional-blocks", "waits-for"}
CAPACITY_RE = re.compile(r"capacity|already (has|have) .*(in[_ ]progress|running)|busy", re.I)
PR_RE = re.compile(r"https?://[^\s)>\]\"']+/pull/\d+")
BARE_PR_RE = re.compile(r"\bPR\s*#(\d+)", re.I)
GATE_LABEL = "gate:build-to-deploy"


class BrError(RuntimeError):
    pass


class _Exit(Exception):
    """Internal short-circuit carrying the final Result."""

    def __init__(self, result: Result):
        self.result = result


# ---------------------------------------------------------------------------
# Default (real) br / dispatch implementations. Tests inject fakes.
# ---------------------------------------------------------------------------
def default_br(meta_repo: Path) -> Callable[..., Any]:
    def br(*args: str, json: bool = True) -> Any:  # noqa: A002 - mirrors interface
        cmd = ["br", *map(str, args)] + (["--json"] if json else [])
        p = subprocess.run(cmd, cwd=meta_repo, capture_output=True, text=True,
                           env={**os.environ, "RUST_LOG": "error"})
        if p.returncode != 0:
            raise BrError(f"{' '.join(cmd)} failed ({p.returncode}): {p.stderr.strip()[:500]}")
        if not json:
            return p.stdout
        return _json.loads(p.stdout) if p.stdout.strip() else None
    return br


def default_dispatch(ctx: Ctx, pm: str | None) -> Callable[..., dict]:
    script = Path(__file__).resolve().parents[3] / "skills" / "dispatch" / "dispatch.sh"

    def dispatch(task_id: str, action: str | None = None, dry_run: bool = False) -> dict:
        cmd = ["bash", str(script)]
        if dry_run:
            cmd.append("--dry-run")
        if action:
            cmd += ["--action", action]
        if pm:
            cmd += ["--pm", pm]
        cmd.append(task_id)
        p = subprocess.run(cmd, cwd=ctx.meta_repo, capture_output=True, text=True,
                           env={**os.environ, "HELIOGRAPH_META_REPO": str(ctx.meta_repo),
                                "HELIOGRAPH_BUDGET_WAIT": "0",  # this handler does the waiting itself
                                "HELIOGRAPH_BUDGET_RESUME": "1" if ctx.budget_resume else "",
                                **({"HELIOGRAPH_WORKER_BUDGET_USD": f"{guard:g}"}
                                   if (guard := ctx.worker_usd if ctx.worker_usd is not None
                                       else (ctx.budget or {}).get("call_guard_usd")) is not None else {})})
        out = p.stdout.strip()
        return {
            "ok": p.returncode == 0,
            "returncode": p.returncode,
            "dispatch_id": None if dry_run or p.returncode else out.splitlines()[-1],
            "stdout": out,
            "stderr": p.stderr.strip(),
            "capacity": p.returncode != 0 and bool(CAPACITY_RE.search(p.stderr)),
        }
    return dispatch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _one(x: Any) -> dict:
    if isinstance(x, list):
        return x[0] if x else {}
    return x or {}


def _issues(x: Any) -> list[dict]:
    if isinstance(x, dict):
        return list(x.get("issues") or [])
    return list(x or [])


def _label(issue: dict, prefix: str) -> str | None:
    for lab in issue.get("labels") or []:
        if lab.startswith(prefix + ":"):
            return lab[len(prefix) + 1:]
    return None


def _natkey(task_id: str) -> list:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", task_id)]


def _dispatch_time(dispatch_id: str) -> float | None:
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{6}Z)", dispatch_id or "")
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()


def _roles_of(meta_repo: Path, identity: str) -> list[str]:
    p = meta_repo / ".claude" / "agents" / identity / "roles.yaml"
    if not p.is_file():
        return []
    names = re.findall(r"^\s*-\s*name:\s*([\w-]+)", p.read_text(), re.M)
    return names


class _Build:
    def __init__(self, epic_id: str, ctx: Ctx):
        self.epic_id = epic_id
        self.ctx = ctx
        self.cfg = {**DEFAULTS, **(ctx.budget or {})}
        self.br = ctx.br or default_br(ctx.meta_repo)
        pm = self.cfg["pm_identity"] or os.environ.get("HELIOGRAPH_AGENT_NAME")
        self.pm = pm
        self.dispatch_fn = ctx.dispatch or default_dispatch(ctx, pm)
        self.sleep = ctx.sleep or time.sleep
        self.now = ctx.now or time.time
        self.t0 = self.now()
        self.dispatches = 0
        self.polls = 0
        self.epic: dict = {}
        self.tasks: dict[str, dict] = {}
        self.gates_open: dict[str, dict] = {}
        self.artifacts: list[str] = []

    # -- logging / results -------------------------------------------------
    def log(self, event: str, **data: Any) -> None:
        self.ctx.log(event, {"epic": self.epic_id, **data})

    def cost(self) -> dict:
        return {"dispatches": self.dispatches, "polls": self.polls,
                "wall_s": int(self.now() - self.t0)}

    def park(self, reason: str, summary: str | None = None, artifacts: list[str] | None = None,
             status: str = "parked", retry: bool = False, kind: str = "other") -> _Exit:
        self.log("park" if status == "parked" else "fail", reason=reason)
        return _Exit(Result(status, summary or reason, reason,  # type: ignore[arg-type]
                            (artifacts or []) + self.artifacts, self.cost(), retry, kind=kind))

    def check_control(self) -> None:
        d = Path(self.ctx.campaign_dir)
        for name, reason in (("STOP", "stopped"), ("PAUSE", "paused")):
            if (d / name).exists():
                raise self.park(reason, f"{reason} by {name} file; no further dispatches", retry=True)

    # -- br loading --------------------------------------------------------
    def show(self, issue_id: str) -> dict:
        return _one(self.br("show", issue_id))

    def refresh_gates(self) -> None:
        self.gates_open = {g["id"]: g for g in _issues(
            self.br("list", "--type", "gate", "--status", "open", "--limit", "0"))}

    def load(self) -> None:
        self.epic = self.show(self.epic_id)
        if not self.epic:
            raise self.park(f"epic {self.epic_id} not found", status="failed")
        self.refresh_gates()
        child_ids = [d["id"] for d in self.epic.get("dependents") or []
                     if d.get("dependency_type") == "parent-child"]
        self.tasks = {}
        for cid in sorted(child_ids, key=_natkey):
            self.tasks[cid] = self.show(cid)

    def reload_task(self, tid: str) -> dict:
        self.tasks[tid] = self.show(tid)
        return self.tasks[tid]

    # -- classification ----------------------------------------------------
    def role(self, t: dict) -> str | None:
        who = t.get("assignee")
        if not who:
            return None
        roles = _roles_of(self.ctx.meta_repo, who)
        for r in roles:
            if (self.ctx.meta_repo / ".claude" / "roles" / f"{r}.yaml").is_file():
                return r
        return roles[0] if roles else None

    def is_final_gate(self, g: dict) -> bool:
        return GATE_LABEL in (g.get("labels") or [])

    def leaf_tasks(self) -> list[dict]:
        return [t for t in self.tasks.values() if t.get("issue_type") != "gate"
                and t.get("issue_type") != "epic"]

    def engineer_tasks(self) -> list[dict]:
        return [t for t in self.leaf_tasks() if self.role(t) == "engineer"]

    def integrator_tasks(self) -> list[dict]:
        return [t for t in self.leaf_tasks() if self.role(t) == "integrator"]

    def blocking_deps(self, t: dict) -> list[dict]:
        return [d for d in t.get("dependencies") or []
                if d.get("dependency_type") in BLOCKING_DEP_TYPES]

    def open_gate_blockers(self) -> str | None:
        """Return gate id if the epic, its child gates or a needed task waits on an open gate."""
        for d in self.blocking_deps(self.epic):
            if d["id"] in self.gates_open:
                return d["id"]
        for t in self.tasks.values():
            if t.get("issue_type") == "gate" and t["id"] in self.gates_open \
                    and not self.is_final_gate(t):
                return t["id"]
        for t in self.leaf_tasks():
            if t.get("status") in SKIP_STATUSES:
                continue
            for d in self.blocking_deps(t):
                if d["id"] in self.gates_open:
                    return d["id"]
        return None

    # -- ordering ----------------------------------------------------------
    def order(self, tasks: list[dict]) -> list[dict]:
        ids = {t["id"] for t in tasks}
        deps = {t["id"]: {d["id"] for d in self.blocking_deps(t) if d["id"] in ids} for t in tasks}
        key = lambda t: (t.get("priority", 2), _natkey(t["id"]))  # noqa: E731
        by_id = {t["id"]: t for t in tasks}
        out: list[dict] = []
        done: set[str] = set()
        pending = sorted(tasks, key=key)
        while pending:
            nxt = next((t for t in pending if deps[t["id"]] <= done), None)
            if nxt is None:
                raise self.park("dependency cycle among tasks: " + ", ".join(by_id))
            out.append(nxt)
            done.add(nxt["id"])
            pending.remove(nxt)
        return out

    def dep_state(self, t: dict) -> str:
        """'ready' | 'wait:<why>' for an engineer task's blocking deps."""
        for d in self.blocking_deps(t):
            st = d.get("status")
            if st == "closed":
                continue
            sib = self.tasks.get(d["id"])
            if sib is not None:
                st = sib.get("status", st)
            if st == "closed":
                continue
            if st == "ready_for_merge" and self.cfg["unmerged_deps"] == "proceed":
                self.log("unmerged_dep", task=t["id"], dep=d["id"])
                continue
            if st == "ready_for_merge":
                return f"unmerged:{d['id']}"
            return f"wait:{d['id']}"
        return "ready"

    # -- workers / dispatch metadata ---------------------------------------
    def metas(self, task_id: str | None = None, worker: str | None = None) -> list[dict]:
        d = Path(self.ctx.meta_repo) / ".claude" / "dispatch-logs"
        out = []
        for p in sorted(d.glob("*.meta.json")) if d.is_dir() else []:
            try:
                m = _json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            if task_id and m.get("task_id") != task_id:
                continue
            if worker and m.get("worker") != worker:
                continue
            out.append(m)
        return out

    def live(self, m: dict) -> bool:
        """Heuristic: `claude -p --output-format text` writes its log at exit, so an
        empty/missing log younger than the task timeout means the worker is running."""
        log = Path(m.get("log") or "")
        try:
            if log.is_file() and log.stat().st_size > 0:
                return False
        except OSError:
            pass
        started = _dispatch_time(m.get("dispatch_id", ""))
        if started is None:
            return False
        return (self.now() - started) < self.cfg["task_timeout_s"]

    def task_live(self, task_id: str) -> bool:
        ms = self.metas(task_id=task_id)
        return bool(ms) and self.live(ms[-1])

    def assignee_busy_elsewhere(self, assignee: str, task_id: str) -> str | None:
        for m in self.metas(worker=assignee):
            if m.get("task_id") != task_id and self.live(m):
                return m["task_id"]
        return None

    # -- comment inspection ------------------------------------------------
    @staticmethod
    def comments(t: dict) -> list[dict]:
        return list(t.get("comments") or [])

    def revise_count(self, t: dict) -> int:
        return sum(1 for c in self.comments(t) if (c.get("text") or "").startswith("dispatch revise"))

    def dispatch_count(self, t: dict) -> int:
        return sum(1 for c in self.comments(t) if (c.get("text") or "").startswith("dispatch ")
                   and BUDGET_RESUME not in c["text"])

    def review_pending(self, t: dict) -> bool:
        """True if a non-dispatch comment by someone other than the worker follows the last dispatch audit."""
        last = -1
        cs = self.comments(t)
        for i, c in enumerate(cs):
            if (c.get("text") or "").startswith("dispatch "):
                last = i
        return any((c.get("author") or "") != t.get("assignee")
                   and not (c.get("text") or "").startswith(("dispatch ", "OWNER ACTION"))
                   for c in cs[last + 1:])

    # -- blocked -----------------------------------------------------------
    def handle_blocked(self, t: dict) -> _Exit:
        self.refresh_gates()
        cs = self.comments(t)
        cand: list[str] = []
        for d in self.blocking_deps(t):
            cand.append(d["id"])
        for d in t.get("dependents") or []:
            cand.append(d["id"])
        for c in cs:
            cand += [g for g in self.gates_open if g in (c.get("text") or "")]
        gate = next((g for g in cand if g in self.gates_open), None)
        if gate:
            return self.park(f"task {t['id']} blocked on gate {gate}", artifacts=[f"gate:{gate}"])
        owner = self.cfg["gate_assignee"]        # the owner's answer is never the reason for the block
        real = [c for c in cs if not (c.get("text") or "").startswith(("dispatch ", "OWNER ANSWER", "OWNER ACTION"))
                and c.get("author") != owner]
        text = (real[-1].get("text") if real else "") or "(no comment)"
        asked = "question" in text.lower()
        return self.park(f"task {t['id']} blocked: {text.strip()}", artifacts=[f"task:{t['id']}"],
                         kind="question" if asked else "other")

    # -- dispatching -------------------------------------------------------
    def pick_action(self, t: dict) -> str | None:
        """None => let dispatch.sh derive (open -> start)."""
        if t.get("status") == "open":
            return "start"
        if t.get("status") == "in_progress":
            if self.dispatch_count(t) == 0:
                return "start"
            return "revise" if self.review_pending(t) else "resume"
        return None

    def usage_room(self) -> None:
        """Block (via ctx.usage_gate) until usage has room for another dispatch."""
        if not self.ctx.usage_gate:
            return
        try:
            self.ctx.usage_gate()
        except UsageHalt as exc:
            raise self.park(f"usage ceiling: {exc}", retry=True, kind="transient")
        except UsageInterrupted as exc:
            raise self.park(exc.reason, f"{exc.reason} by control file; no further dispatches", retry=True)

    def usage_lease(self, label: str) -> Any:
        """Block until usage has room, then a lease (the run's budget) from ctx.usage_lease; None without one."""
        if not self.ctx.usage_lease:
            self.usage_room()
            return None
        try:
            return self.ctx.usage_lease(label)
        except UsageHalt as exc:
            raise self.park(f"usage ceiling: {exc}", retry=True, kind="transient")
        except UsageInterrupted as exc:
            raise self.park(exc.reason, f"{exc.reason} by control file; no further dispatches", retry=True)

    def result_path(self, tid: str, dispatch_id: str | None) -> Path | None:
        """Where dispatch.sh writes the worker's `--output-format json` result (cost) for this dispatch."""
        ms = [m for m in self.metas(task_id=tid) if not dispatch_id or m.get("dispatch_id") == dispatch_id]
        log = (ms[-1].get("log") if ms else None) or ""
        return Path(log[:-4] + ".result.json") if log.endswith(".log") else None

    def budget_stopped(self, tid: str) -> bool:
        """True if the task's last worker ended because it ran out of budget or usage."""
        path = self.result_path(tid, None)
        try:
            res = _json.loads(path.read_text()) if path else {}
        except (OSError, ValueError):
            return False
        why = f"{res.get('subtype')} {res.get('result')}".lower()
        return bool(res.get("is_error")) and any(w in why for w in BUDGET_WORDS)

    def hold_if_overspending(self, tid: str) -> None:
        """After 3 max-budget stops, spend no more: wait until the owner deletes the .waiting file."""
        path = self.result_path(tid, None)
        if _json.loads(path.read_text()).get("subtype") != "error_max_budget_usd":
            return
        stops = self.__dict__.setdefault("budget_stops", {})
        stops[tid] = stops.get(tid, 0) + 1
        if stops[tid] < 3:
            return
        mark = path.with_suffix(".waiting")
        mark.write_text(f"{tid}: {stops[tid]} budget stops. Delete this file to retry.\n")
        why = f"OWNER ACTION: {tid} ran out of budget {stops[tid]} times; waiting until {mark} is deleted"
        self.log("budget_held", task=tid, why=why)
        try:
            self.br("comments", "add", tid, "--actor", "campaign", "--message", why, json=False)
        except Exception as exc:  # noqa: BLE001 - the log line above still surfaces it
            self.log("comment_failed", task=tid, error=str(exc))
        while mark.exists():
            self.check_control()
            self.sleep(30)
        stops[tid] = 0

    def do_dispatch(self, t: dict, action: str | None) -> None:
        tid = t["id"]
        if action == "revise" and self.revise_count(t) >= self.cfg["max_revisions"]:
            raise self.park(f"task {tid} needs revision again after {self.revise_count(t)} "
                            f"automatic revise dispatch(es); limit reached",
                            artifacts=[f"task:{tid}"], kind="review")
        backoff = self.cfg["capacity_backoff_s"]
        waited = 0.0
        while True:
            self.check_control()
            who = t.get("assignee") or ""
            busy = self.assignee_busy_elsewhere(who, tid)
            res: dict = {}
            lease = None
            if busy:
                self.usage_room()
                res = {"ok": False, "capacity": True, "stderr": f"{who} busy on {busy}"}
            else:
                lease = self.usage_lease(f"{self.epic_id}/{tid} {action or 'start'}")
                self.ctx.worker_usd = lease.usd if lease else None
                self.ctx.budget_resume = action == "resume" and self.budget_stopped(tid)
                try:
                    res = self.dispatch_fn(tid, action=action, dry_run=False)
                finally:
                    self.ctx.worker_usd, self.ctx.budget_resume = None, False
                self.dispatches += 1 if res.get("ok") else 0
            if res.get("ok"):
                if lease:
                    lease.attach(result=self.result_path(tid, res.get("dispatch_id")))
                self.log("dispatch", task=tid, action=action, worker=who,
                         dispatch_id=res.get("dispatch_id"), **({"budget_usd": lease.usd} if lease else {}))
                return
            if lease:
                lease.release()
            err = (res.get("stderr") or res.get("stdout") or "").strip()
            if res.get("capacity") or CAPACITY_RE.search(err):
                if waited >= self.cfg["capacity_max_wait_s"]:
                    raise self.park(f"capacity: {who} unavailable for {int(waited)}s ({err[:200]})", kind="transient")
                self.log("capacity_wait", task=tid, worker=who, backoff_s=backoff, detail=err[:200])
                self.sleep(backoff)
                waited += backoff
                backoff = min(backoff * 2, self.cfg["capacity_backoff_max_s"])
                continue
            self.log("dispatch_refused", task=tid, action=action, detail=err[:500])
            raise self.park(f"dispatch of {tid} refused: {err[:500]}", status="failed", kind="transient")

    def revise_requested(self) -> list[dict]:
        """Engineer tasks the integrator sent back: in_progress, not running, with a review
        comment newer than their last dispatch."""
        out = []
        for t in self.engineer_tasks():
            t = self.reload_task(t["id"])
            if t.get("status") == "in_progress" and self.review_pending(t) and not self.task_live(t["id"]):
                out.append(t)
        return out

    def wait_for(self, tid: str, accept: set[str], watch: Callable[[], str | None] | None = None,
                 soft_blocked: Callable[[], bool] | None = None) -> dict:
        """Poll until task status ∈ accept. Parks on blocked/timeout/dead worker."""
        deadline = self.now() + self.cfg["task_timeout_s"]
        dead_polls = 0
        while True:
            t = self.reload_task(tid)
            self.polls += 1
            st = t.get("status")
            if st in accept:
                self.log("wait_done", task=tid, status=st)
                return t
            # a live worker may not have flipped the status yet: `blocked` is only final once it exits
            if st == "blocked" and not self.task_live(tid):
                if soft_blocked and soft_blocked():
                    self.log("wait_interrupted", task=tid, why="blocked with revise request")
                    return t
                raise self.handle_blocked(t)
            if watch:
                w = watch()
                if w:
                    self.log("wait_interrupted", task=tid, why=w)
                    return t
            if self.now() >= deadline:
                self.log("timeout", task=tid, status=st)
                raise self.park(f"timeout: {tid} still {st} after {self.cfg['task_timeout_s']}s "
                                f"(worker left running)", artifacts=[f"task:{tid}"])
            if st != "closed" and not self.task_live(tid):
                dead_polls += 1
                if dead_polls >= self.cfg["exit_grace_polls"] and self.budget_stopped(tid):
                    until = self.now() + 1800
                    self.hold_if_overspending(tid)
                    self.log("usage_wait", task=tid, why="worker ran out of budget", until=until)
                    while self.now() < until:
                        self.check_control()
                        self.sleep(30)
                    self.do_dispatch(t, "resume")
                    deadline, dead_polls = self.now() + self.cfg["task_timeout_s"], 0
                if dead_polls >= self.cfg["exit_grace_polls"]:
                    raise self.park(f"worker for {tid} exited but task is still {st}",
                                    artifacts=[f"task:{tid}"])
            else:
                dead_polls = 0
            self.check_control()
            self.log("wait", task=tid, status=st)
            self.sleep(self.cfg["poll_interval_s"])

    # -- gate / PR ---------------------------------------------------------
    def find_pr(self) -> str | None:
        texts = [self.epic.get("description") or ""]
        for t in [self.epic, *self.tasks.values()]:
            texts += [c.get("text") or "" for c in self.comments(t)]
        for t in self.tasks.values():
            if t.get("issue_type") == "gate":
                texts += [t.get("description") or "", t.get("design") or ""]
        found = [m for s in texts for m in PR_RE.findall(s)]
        if found:
            return found[-1]
        for s in reversed(texts):             # a bare "PR #N" (integrators often write only that): resolve its URL
            for n in reversed(BARE_PR_RE.findall(s)):
                url = self.resolve_pr(n)
                if url:
                    self.log("pr_resolved", pr=n, url=url)
                    return url
        return None

    def resolve_pr(self, n: str) -> str | None:
        gh = self.cfg.get("gh")
        if gh is None:
            from .. import guide
            slug = _label(self.epic, "repo")
            cwd = Path(self.ctx.meta_repo) / slug if slug and (Path(self.ctx.meta_repo) / slug).is_dir() else None
            gh = lambda a: guide.default_gh(a, cwd=cwd)  # noqa: E731
        from .. import guide
        return guide.resolve_pr_url(gh, n)

    def find_gate(self) -> dict | None:
        for g in self.tasks.values():          # parented under the epic (gate-tasks.md)
            if g.get("issue_type") == "gate" and self.is_final_gate(g):
                return g
        for g in _issues(self.br("list", "--type", "gate", "--label", GATE_LABEL, "--all",
                                 "--limit", "0")):   # unparented, but names the epic
            if self.epic_id in (g.get("title") or "") + (g.get("description") or ""):
                return g
        return None

    def branching(self) -> tuple[str | None, bool]:
        try:
            return branching(self.epic.get("description"))
        except ValueError as exc:
            raise self.park(f"invalid campaign block on {self.epic_id}: {exc}")

    def unmerged_repos(self, base: str) -> list[str]:
        """Repos of this epic where `epic/<id>` is not verifiably contained in `base`."""
        meta = Path(self.ctx.meta_repo)
        bad = []
        for slug in sorted({_label(t, "repo") or _label(self.epic, "repo") or "" for t in self.engineer_tasks()}):
            repo = meta / slug if slug and (meta / slug / ".git").exists() else meta
            p = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor",
                                f"refs/heads/epic/{self.epic_id}", f"refs/heads/{base}"], capture_output=True)
            if p.returncode != 0:
                bad.append(slug or meta.name)
        return bad

    def finish_feature(self, base: str) -> Result:
        """Feature mode: the round ends at the merge into the feature branch; no PR, no gate."""
        branch = f"epic/{self.epic_id}"
        bad = self.unmerged_repos(base)
        if bad:
            raise self.park(f"integrator finished but {branch} is not merged into {base} in: {', '.join(bad)}",
                            artifacts=[f"branch:{branch}"], kind="review")
        self.log("feature_merged", base=base)
        return Result("done", f"build epic {self.epic_id}: {branch} merged into {base}", None,
                      [f"branch:{branch}", f"base:{base}"], self.cost())

    def finish(self) -> Result:
        base, feature = self.branching()
        if feature:
            return self.finish_feature(base)
        pr = self.find_pr()
        gate = self.find_gate()
        branch = f"epic/{self.epic_id}"
        if gate is None:
            if not pr:
                raise self.park("integrator finished but no PR url and no gate:build-to-deploy "
                                "recorded; needs a human/integrator look", artifacts=[f"branch:{branch}"])
            gate = self.file_gate(pr)
        elif not gate.get("assignee"):
            self.log("gate_unassigned", gate=gate["id"])
        elif gate["assignee"] != self.cfg["gate_assignee"]:
            self.log("gate_assignee_differs", gate=gate["id"], assignee=gate["assignee"])
        self.log("gate_verified", gate=gate["id"], pr=pr)
        arts = [f"branch:{branch}"] + ([f"pr:{pr}"] if pr else []) + [f"gate:{gate['id']}"]
        res = Result("done", f"build epic {self.epic_id} at integration: {branch}"
                     + (f", PR {pr}" if pr else ", PR url not recorded")
                     + f", awaiting {GATE_LABEL} {gate['id']}", None, arts, self.cost())
        if self.ctx.awaiting_ok:   # in a campaign: dependents wait on this gate (and on the epic being closed)
            res.awaiting = gate["id"]
        return res

    def file_gate(self, pr: str) -> dict:
        slug = _label(self.epic, "initiative") or "unknown"
        labels = [GATE_LABEL, f"initiative:{slug}"] + [l for l in self.epic.get("labels") or []
                                                      if l.startswith("repo:")]
        args = ["create", f"Gate: build-to-deploy — {slug}", "--type", "gate", "--priority", "1",
                "--assignee", self.cfg["gate_assignee"], "--labels", ",".join(labels),
                "--parent", self.epic_id,
                "--description", f"## What's being approved\n\nMerge PR {pr} for {self.epic_id} "
                                 f"(branch epic/{self.epic_id}) and open deploy epic(s).\n\n"
                                 f"## How to approve\n\nClose this task with --reason \"approved: ...\"."]
        if self.pm:
            args += ["--actor", self.pm]
        g = _one(self.br(*args))
        self.log("gate_filed", gate=g.get("id"), pr=pr)
        return g

    # -- main flow ---------------------------------------------------------
    def plan(self) -> tuple[list[dict], list[dict]]:
        self.check_control()
        self.load()
        if self.epic.get("status") == "closed":
            raise _Exit(Result("done", f"epic {self.epic_id} already closed", None, [], self.cost()))
        self.branching()      # a bad base/mode setting parks before anything is dispatched
        eng, integ = self.engineer_tasks(), self.integrator_tasks()
        if not eng:      # an umbrella epic: no engineer task of its own, only child epics (see handlers/plan.py)
            from . import plan as plan_stage
            umbrella = plan_stage.umbrella_result(self.br, self.epic, self.pm)
            if umbrella:
                raise _Exit(umbrella)
        unassigned = [t["id"] for t in self.leaf_tasks() if not self.role(t)
                      and t.get("status") not in SKIP_STATUSES]
        if not self.leaf_tasks():
            raise self.park("needs plan: epic has no leaf tasks")
        gate = self.open_gate_blockers()
        if gate:
            raise self.park(f"blocked on open gate {gate}", artifacts=[f"gate:{gate}"])
        for t in self.engineer_tasks():
            if t.get("status") == "blocked" and not self.task_live(t["id"]):
                raise self.handle_blocked(t)
        if unassigned:
            raise self.park("tasks without an engineer/integrator assignee: " + ", ".join(unassigned),
                             kind="transient")
        if not eng:
            raise self.park("needs plan: no engineer tasks")
        ordered = self.order(eng)
        self.log("plan", order=[t["id"] for t in ordered],
                 statuses={t["id"]: t["status"] for t in ordered},
                 integrator=[t["id"] for t in integ])
        return ordered, integ

    def run_dry(self, ordered: list[dict], integ: list[dict]) -> Result:
        would, errors = [], []
        todo = [t for t in ordered if t.get("status") not in SKIP_STATUSES]
        if all(t.get("status") in TERMINAL_OK for t in ordered) and not integ:
            raise self.park("needs integrator task")
        for t in todo + [i for i in integ if i.get("status") == "open"]:
            r = self.dispatch_fn(t["id"], action=self.pick_action(t), dry_run=True)
            ok = bool(r.get("ok"))
            self.log("dry_run_dispatch", task=t["id"], ok=ok)
            (would if ok else errors).append(t["id"] if ok else f"{t['id']}: "
                                             f"{(r.get('stderr') or '')[:200]}")
        if not integ:
            errors.append("no integrator task (would park: needs integrator task)")
        summary = (f"dry-run: order {[t['id'] for t in ordered]}; would dispatch {would}"
                   f"; integrator {[i['id'] for i in integ]}")
        if errors:
            self.log("park", reason="dry-run validation", errors=errors)
            return Result("parked", summary + f"; problems: {errors}", "dry-run validation failed",
                          [], self.cost())
        return Result("done", summary, None, [], self.cost())

    def engineers_pending(self) -> list[dict]:
        return [t for t in self.engineer_tasks() if t.get("status") not in SKIP_STATUSES]

    def run_engineers(self) -> None:
        while True:
            self.check_control()
            for t in self.engineer_tasks():
                self.reload_task(t["id"])
                if self.tasks[t["id"]].get("status") == "blocked" and not self.task_live(t["id"]):
                    raise self.handle_blocked(self.tasks[t["id"]])
            gate = self.open_gate_blockers()
            if gate:
                raise self.park(f"blocked on open gate {gate}", artifacts=[f"gate:{gate}"])
            pending = self.order(self.engineers_pending())
            if not pending:
                return
            # a live worker (ours from a previous run) is waited on first
            live = next((t for t in pending if t["status"] in ("in_progress", "blocked")
                         and self.task_live(t["id"])), None)
            if live:
                self.log("resume_wait", task=live["id"])
                self.wait_for(live["id"], TERMINAL_OK)
                continue
            nxt, why = None, []
            for t in pending:
                ds = self.dep_state(t)
                if ds == "ready":
                    nxt = t
                    break
                why.append(f"{t['id']}: {ds}")
            if nxt is None:
                raise self.park("no dispatchable task: " + "; ".join(why))
            action = self.pick_action(nxt)
            self.do_dispatch(nxt, action)
            if action == "revise":
                self.log("revise", task=nxt["id"], n=self.revise_count(nxt) + 1)
            self.wait_for(nxt["id"], TERMINAL_OK)

    def run_integrator(self, integ: list[dict]) -> None:
        for i in sorted(integ, key=lambda t: _natkey(t["id"])):
            if i.get("status") in TERMINAL_OK:
                continue
            while True:
                self.check_control()
                i = self.reload_task(i["id"])
                if i["status"] in TERMINAL_OK:
                    break
                if i["status"] == "blocked" and not self.task_live(i["id"]):
                    # the integrator reviewed, sent an engineer task back and parked itself: a revise request
                    sent_back = self.revise_requested()
                    if not sent_back:
                        raise self.handle_blocked(i)
                    self.log("integrator_requested_changes", tasks=[t["id"] for t in sent_back],
                             integrator_status="blocked")
                    self.br("update", i["id"], "--status", "open",
                            *(["--actor", self.pm] if self.pm else []), json=False)
                    i = self.reload_task(i["id"])
                if self.dispatch_count(i) >= self.cfg["max_integrator_dispatches"]:
                    raise self.park(f"integrator task {i['id']} dispatched "
                                    f"{self.dispatch_count(i)} times without completing")
                regress = [t for t in self.engineer_tasks() if self.reload_task(t["id"])["status"]
                           in ("in_progress", "open")]
                if regress and not self.task_live(i["id"]):
                    self.log("integrator_requested_changes", tasks=[t["id"] for t in regress])
                    self.run_engineers()          # allows at most max_revisions revise per task
                    continue
                if i["status"] in ("in_progress", "blocked") and self.task_live(i["id"]):
                    self.log("integrator_live", task=i["id"])
                else:
                    action = "start" if i["status"] == "open" else "resume"
                    self.log("integrator", task=i["id"], action=action)
                    self.do_dispatch(i, action)
                watch = lambda: ("changes requested" if any(  # noqa: E731
                    self.reload_task(t["id"])["status"] == "in_progress"
                    for t in self.engineer_tasks()) and not self.task_live(i["id"]) else None)
                self.wait_for(i["id"], TERMINAL_OK, watch=watch,
                              soft_blocked=lambda: bool(self.revise_requested()))

    def execute(self) -> Result:
        try:
            ordered, integ = self.plan()
            if self.ctx.dry_run:
                return self.run_dry(ordered, integ)
            self.run_engineers()
            if not integ:
                raise self.park("needs integrator task: all engineer tasks are ready_for_merge",
                                artifacts=[f"branch:epic/{self.epic_id}"])
            self.run_integrator(integ)
            return self.finish()
        except _Exit as e:
            return e.result


def run(epic_id: str, ctx: Ctx) -> Result:
    return _Build(epic_id, ctx).execute()
