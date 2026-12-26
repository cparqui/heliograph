"""Automatic fixes for an experiment whose series halted on run / implement failures.

A fix is a `kind:fix` epic under the experiment (never pulled by a campaign on its own) with one task:

  lab fix      researcher, in the lab repo, on a branch cut from the series tip. The result is checked from git,
               not from the agent's words, then fast-forwarded into the series branch. Changes to what is measured
               wait for the owner's gate.
  product fix  engineer + integrator in the product repo, through the build handler: PR and owner merge gate.

The record lives in the lab's git dir (``heliograph-fixes/<experiment>.json``), so a resumed or later campaign
continues the same fix and counts the same attempts.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path

from .. import reposync
from .build import _one, _roles_of, run as run_build

from experiment import driver as xd
from experiment import loop as xl

DEFAULT_MAX_FIXES, POLL_S, MAX_DISPATCHES = 2, 60, 3
FIXABLE = ("failures",)

DATA_SUFFIXES = {".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".parquet", ".txt", ".ini", ".env"}
CHECK = re.compile(r"\b(assert\w*|raise|sys\.exit|exact\w*|tol(erance)?|threshold\w*)\b", re.I)
MEASURE = re.compile(r"max[_-]?(new[_-]?|output[_-]?|completion[_-]?)?tokens|max[_-]output|n_predict|num_predict|"
                     r"temperature|top[_-][pk]\b|\bseed\b|n[_-]samples|num[_-]ctx|--limit\b|holdout", re.I)
# a comparison, a tolerance or a new exception handler on any changed line; a condition that was changed or removed
COMPARE = re.compile(r"==|!=|<=|>=|(?<![-<>=])[<>](?![<>=])|\s-(eq|ne|lt|le|gt|ge)\s|isclose|allclose|"
                     r"(abs|rel)_tol|\b[ar]tol\b|eps(ilon)?\b|places=|delta=|\de-\d", re.I)
CONDITION = re.compile(r"^-\s*((el)?if|while)\b|^\+\s*except\b")
FAILED_CHECK = re.compile(r"AssertionError|\bassert|mismatch|toleran|exactness|not (equal|close)|do(es)?(n't| not) match|"
                          r"\b(check|validation|verification)\b[^\n]{0,60}\bfail|"
                          r"\bfail\w*[^\n]{0,60}\b(check|validation|verification)\b", re.I)


class Pending(Exception):
    """A fix is under way; `str` says so in plain words."""


def fixable(reason: str) -> bool:
    return xd.halt_kind(reason) in FIXABLE or "preflight failed" in reason


def signature(error: str) -> str:
    text = re.sub(r"\(log: [^)]*\)|^\d+ failures in a row:\s*|^refused:\s*", "", error.strip())
    return re.sub(r"0x[0-9a-f]+|\d+", "N", " ".join(text.split()).lower())[:300]


def short(error: str) -> str:
    return re.sub(r"\s*\(log: [^)]*\)|^\d+ failures in a row:\s*", "", error.strip())[:200]


def _timeout_only(lab: Path, base: str, tip: str, path: str) -> bool:
    try:
        a, b = (json.loads(xd.git(lab, "show", f"{r}:{path}", check=True).stdout) for r in (base, tip))
        return {**a, "timeout_s": 0} == {**b, "timeout_s": 0}
    except Exception:  # noqa: BLE001 - new, removed or unreadable: not provably harmless
        return False


def needs_owner(lab: Path, base: str, tip: str) -> list[str]:
    """Why the change base..tip may alter what is measured; empty if it is safe to apply. Read from git alone."""
    out = []
    rows = xd.git(lab, "diff", "--numstat", "--no-renames", base, tip, check=True).stdout.splitlines()
    for row in rows:
        added, _, path = row.split("\t", 2)
        p = Path(path)
        if "protected" in p.parts or p.name == "goals.yaml":
            out.append(f"{path}: the scorer, thresholds or pass criteria")
        elif p.name == "spec.json" and _timeout_only(lab, base, tip, path):
            continue
        elif added == "-" or "data" in p.parts or p.suffix.lower() in DATA_SUFFIXES:
            out.append(f"{path}: data or run settings")
        elif "tests" in p.parts or p.name.startswith("test_"):
            out.append(f"{path}: a check")
        else:
            diff = xd.git(lab, "diff", "--no-renames", "-U0", base, tip, "--", path, check=True).stdout
            lines = [l for l in diff.splitlines() if l[:1] in "+-" and not l.startswith(("+++", "---"))]
            if any(MEASURE.search(l) for l in lines):
                out.append(f"{path}: a setting that changes what is measured (e.g. output limits)")
            elif any(l.startswith("-") and CHECK.search(l) for l in lines):
                out.append(f"{path}: a check is changed or removed")
            elif any(COMPARE.search(l[1:]) or CONDITION.search(l) for l in lines):
                out.append(f"{path}: a condition, comparison or tolerance is changed")
    return out


class Fixer:
    def __init__(self, charter, base: "xd.Series"):
        """`charter`: the experiment's _Charter (its br, dispatch, wait and gate machinery)."""
        self.c, self.base = charter, base
        self.ctx, self.lab = charter.ctx, base.lab_root
        self.max = int((self.ctx.budget or {}).get("max_fixes", DEFAULT_MAX_FIXES))
        self.path = xl.record_path(self.lab, base.name).parent.parent / "heliograph-fixes" / f"{base.name}.json"

    # -- record ------------------------------------------------------------
    def attempts(self) -> list[dict]:
        return json.loads(self.path.read_text()) if self.path.exists() else []

    def save(self, rows: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(rows, indent=2) + "\n")

    def words(self, a: dict) -> str:
        who = "researcher" if a["role"] == "researcher" else f"engineer in {a['repo']}"
        return f"series {a['series']} failed: {short(a['error'])}. A fix is under way ({who}, task {a['task']})"

    # -- filing ------------------------------------------------------------
    def identity(self, role: str) -> str:
        if role == "researcher" and (t := self.c.researcher_task()) and t.get("assignee"):
            return t["assignee"]
        for d in sorted((Path(self.ctx.meta_repo) / ".claude" / "agents").glob("*/")):
            if role in _roles_of(self.ctx.meta_repo, d.name):
                return d.name
        raise xl.Park(f"no identity holds the role {role}; which agent should fix this?")

    def product_repo(self, log: str | None) -> str | None:
        """Repo slug of the innermost traceback frame, when it lies in a repo other than the lab."""
        if not log or not Path(log).is_file():
            return None
        meta, found = Path(self.ctx.meta_repo).resolve(), None
        for f in re.findall(r'File "([^"]+)"', Path(log).read_text(errors="replace")):
            try:
                rel = Path(f).resolve().relative_to(meta).parts
            except (ValueError, OSError):
                continue
            if len(rel) > 1 and not rel[0].startswith(".") and ".venv" not in rel and (meta / rel[0] / ".git").exists():
                found = None if (meta / rel[0]).resolve() == self.lab.resolve() else rel[0]
        return found

    def create(self, title: str, kind: str, labels: list[str], parent: str, desc: str, assignee: str = "") -> str:
        args = ["create", title, "--type", kind, "--priority", "1", "--labels", ",".join(labels),
                "--parent", parent, "--description", desc]
        args += (["--assignee", assignee] if assignee else []) + (["--actor", self.c.pm] if self.c.pm else [])
        return _one(self.c.br(*args))["id"]

    def on_failure(self, s: "xd.Series", error: str) -> None:
        """File the fix of a failed series and raise Pending; raise Park when no further fix may be tried."""
        rows, sig = self.attempts(), signature(error)
        if any(a["sig"] == sig for a in rows):
            raise xl.Park(f"the same error came back after an automatic fix: {short(error)}. Please look at it.")
        if len(rows) >= self.max:
            raise xl.Park(f"{len(rows)} automatic fixes were tried and series {s.name} still fails: {short(error)}")
        m = re.search(r"\(log: ([^)]*)\)", error)
        log = m.group(1) if m else None
        self.c.load()
        repo = self.product_repo(log)
        self.file(rows, s, error, sig, log, repo)

    def file(self, rows: list, s: "xd.Series", error: str, sig: str, log: str | None, repo: str | None) -> None:
        role = "engineer" if repo else "researcher"
        slug = repo
        if not repo:
            if self.lab.resolve().parent != Path(self.ctx.meta_repo).resolve():
                raise xl.Park(f"cannot dispatch a fix: lab {self.lab} is not a repo of this project. {short(error)}")
            slug = self.lab.resolve().name
        who = self.identity(role)
        integrator = self.identity("integrator") if repo else ""
        init = [l for l in self.c.epic.get("labels") or [] if l.startswith("initiative:")]
        labels = [*init, f"repo:{slug}"]
        desc = (f"Series {s.name} (lab {self.lab}, branch {s.branch}) halted:\n\n{error}\n\n"
                + (f"Log: {log}\n\n" if log else "")
                + "Fix the cause only and commit on your task branch. Never loosen or remove a check: a failing check "
                "may mean the result is wrong. Do not change protected/, goals.yaml, thresholds, pass criteria, data "
                "or settings that alter what is measured (e.g. output limits) unless that is the only fix; such a "
                "change waits for the owner. If a prerequisite is missing or something is unclear, do not invent "
                "it: comment the question and set the task to blocked."
                + ("" if repo else " If the fault is in a product repo, change nothing, comment "
                   "`FIX-IN-REPO: <repo>` and set ready_for_merge."))
        title = f"Fix: series {s.name} — {short(error)[:80]}"
        epic = self.create(title, "epic", ["kind:fix", *labels], self.c.epic_id, desc)
        task = self.create(title, "task", [f"role:{role}", *labels], epic, desc, who)
        tip = xd.git(self.lab, "rev-parse", "--verify", f"refs/heads/{s.branch}", check=True).stdout.strip()
        if repo:
            integ = self.create(f"Integrate {title}", "task", ["role:integrator", *labels], epic,
                                "Review, merge into the epic branch, push, open a PR.", integrator)
            self.c.br("dep", "add", integ, task, json=False)
        else:
            xd.git(self.lab, "branch", f"epic/{epic}", tip, check=True)
        rows.append({"sig": sig, "error": error, "log": log, "series": s.name, "branch": s.branch, "role": role,
                     "repo": slug, "epic": epic, "task": task, "base": tip, "done": False})
        self.save(rows)
        self.c.log("fix_filed", task=task, role=role, repo=slug, error=short(error))
        raise Pending(self.words(rows[-1]))

    # -- progress ----------------------------------------------------------
    def advance(self) -> None:
        """Take the unfinished fix as far as it goes now: returns once applied (or there is none)."""
        rows = self.attempts()
        if not rows or rows[-1]["done"]:
            return
        a = rows[-1]
        self.c.load()
        t = self.c.reload_task(a["task"])
        accept = {"ready_for_merge", "closed"}
        if t["status"] not in accept:
            if not self.c.task_live(t["id"]):
                if t["status"] == "blocked":
                    raise self.c.handle_blocked(t)
                if self.c.assignee_busy_elsewhere(t.get("assignee") or "", t["id"]):
                    raise Pending(self.words(a) + "; waiting for the agent to be free")
                if a.get("dispatches", 0) >= MAX_DISPATCHES:
                    raise self.give_up(rows, a, f"the agent stopped {MAX_DISPATCHES} times without finishing the fix "
                                                f"of {short(a['error'])} (task {t['id']})")
                self.c.do_dispatch(t, self.c.pick_action(t))
                a["dispatches"] = a.get("dispatches", 0) + 1
                self.save(rows)
            # hand control back while the worker is alive; dead or budget-stopped workers are wait_for's business
            t = self.c.wait_for(t["id"], accept, watch=lambda: "running" if self.c.task_live(a["task"]) else None)
            if t["status"] not in accept:
                raise Pending(self.words(a))
        (self.product if a["role"] == "engineer" else self.apply)(rows, a)

    def finish(self, rows: list, a: dict, note: str) -> None:
        for i in (a["task"], a["epic"]):
            if self.c.show(i).get("status") != "closed":
                self.c.br("close", i, "--reason", note, *(["--actor", self.c.pm] if self.c.pm else []), json=False)
        a["done"] = True
        self.save(rows)

    def give_up(self, rows: list, a: dict, why: str) -> "xl.Park":
        """End this attempt without applying it (it still counts), so a later retry runs the series again. Not
        ended while the series branch holds changes that may not run."""
        self.guard(a)
        a["done"] = True
        self.save(rows)
        return xl.Park(why)

    def product(self, rows: list, a: dict) -> None:
        res = run_build(a["epic"], replace(self.ctx, awaiting_ok=True))
        gate = res.awaiting or next((x[5:] for x in res.artifacts if x.startswith("gate:")), None)
        self.c.refresh_gates()
        if gate and gate in self.c.gates_open:
            raise xl.Park(f"{self.words(a)}; its PR waits for your merge approval ({gate})", retry=True, gate=gate)
        if gate:
            g = self.c.show(gate)
            why = (g.get("close_reason") or g.get("reason") or "").strip()
            if not why.lower().startswith("approved"):
                raise self.give_up(rows, a, f"the fix of {short(a['error'])} was not approved in {gate}: {why[:200]}")
        elif res.status != "done":
            raise xl.Park(f"the fix of {short(a['error'])} did not finish: {res.reason}", retry=res.retry)
        reposync.sync_repos(self.ctx.meta_repo, [a["repo"]], lambda *x, **k: None)
        self.restart(a, approved=self.guard(a) == "other")
        self.finish(rows, a, "fix merged")

    # -- what may run ------------------------------------------------------
    def series(self, a: dict) -> "xd.Series":
        return xd.Series(self.lab, a["series"], a["branch"])

    def rev(self, ref: str) -> str:
        return xd.git(self.lab, "rev-parse", "--verify", "--quiet", f"refs/heads/{ref}").stdout.strip()

    def task_tip(self, a: dict) -> str:
        return self.rev(f"agent-{self.c.show(a['task']).get('assignee')}/task-{a['task']}")

    def same(self, a: dict, ref: str, other: str) -> bool:
        """Equal but for the series' state file, which the driver itself commits."""
        state = self.series(a).state.relative_to(self.lab).as_posix()
        diff = xd.git(self.lab, "diff", "--no-renames", "--name-only", ref, other, check=True).stdout.splitlines()
        return all(path == state for path in diff)

    def descends(self, a: dict, ref: str) -> bool:
        return xd.git(self.lab, "merge-base", "--is-ancestor", a["base"], ref).returncode == 0

    def reasons(self, a: dict, ref: str) -> list[str]:
        why = needs_owner(self.lab, a["base"], ref)
        log = Path(a["log"]) if a.get("log") else None
        said = a["error"] + "\n" + (log.read_text(errors="replace")[-4000:] if log and log.is_file() else "")
        if FAILED_CHECK.search(said):
            why.append("the run failed a check, so the result itself may be wrong: any change in answer to it")
        return why

    def approve(self, a: dict, ref: str, why: list[str]) -> None:
        """Return once the owner approved base..ref; keyed by the exact commit: what is approved is what runs."""
        s = self.series(a)
        key = hashlib.sha256(f"{a['base']}..{ref}".encode()).hexdigest()
        held = not self.same(a, a["base"], s.branch)
        try:
            self.c.approve_change(s, key, f"An automatic fix for \"{short(a['error'])}\" needs your approval:\n- "
                                  + "\n- ".join(why) + f"\n\nReview: git -C {self.lab} diff {a['base'][:12]} {ref[:12]}\n"
                                  + (f"It is already on {s.branch}; the series does not run until you approve it, or "
                                     f"reset the branch to {a['base'][:12]}." if held else "It is applied on approval."))
        except xl.Park as e:
            if e.retry or not held:
                raise
            raise xl.Park(f"{e}. {s.branch} still holds that change, so the series is not run; to drop it, reset "
                          f"the branch to {a['base'][:12]}")

    def guard(self, a: dict) -> str:
        """Raise unless what the series branch holds may run. Returns what it holds: "base" (as when the fix was
        filed), "tip" (the fix) or "other" (something else, which the owner approved)."""
        now, tip = self.rev(a["branch"]), self.task_tip(a)
        if self.same(a, a["base"], now):
            return "base"
        if tip and self.same(a, tip, now) and self.descends(a, tip):
            if why := self.reasons(a, tip):
                self.approve(a, tip, why)
            return "tip"
        self.approve(a, now, ["commits on the series branch that did not come through the fix's task branch",
                              *self.reasons(a, now)])
        return "other"

    def bless(self, a: dict) -> None:
        """Record what the owner approved, so the experiment does not ask again."""
        if rec := xl.load(self.lab, self.base.name):
            xd.ensure_branch(self.series(a))
            rec["approved"] = xl.fingerprint(self.series(a))
            xl.save(self.lab, rec)

    def apply(self, rows: list, a: dict) -> None:
        t = self.c.show(a["task"])
        branch, s = f"agent-{t.get('assignee')}/task-{a['task']}", self.series(a)
        tip = self.task_tip(a)
        try:
            held = self.guard(a)
        except xl.Park as e:
            if not e.retry and self.same(a, a["base"], s.branch):
                self.give_up(rows, a, str(e))
            raise
        if held == "other":
            self.bless(a)
            self.restart(a, approved=True)
            return self.finish(rows, a, f"the owner approved what is on {s.branch}")
        if not tip or tip == a["base"]:
            said = " ".join(c.get("text") or "" for c in self.c.comments(t))
            m = re.search(r"FIX-IN-REPO:\s*([\w.-]+)", said)
            repo = m.group(1) if m else None
            if repo and not repo.startswith(".") and (Path(self.ctx.meta_repo) / repo / ".git").exists():
                self.finish(rows, a, f"the fault is in {repo}")
                rows.pop()   # one fix, handed on: it counts once
                self.file(rows, s, a["error"], a["sig"], a["log"], repo)
            raise self.give_up(rows, a, f"the fix agent changed nothing for: {short(a['error'])}. Its note: {said[-300:] or 'none'}")
        if not self.descends(a, tip):
            raise self.give_up(rows, a, f"{branch} is not built on the series branch; not applied")
        why = self.reasons(a, tip)
        if why:
            try:
                self.approve(a, tip, why)
            except xl.Park as e:
                if not e.retry:   # the owner said no
                    self.give_up(rows, a, str(e))
                raise
        xd.ensure_branch(s)
        if held == "base":
            p = xd.git(self.lab, "merge", "-q", "--no-edit", tip)
            if p.returncode:
                xd.git(self.lab, "merge", "--abort")
                raise xl.Park(f"could not apply the fix to {s.branch}: {(p.stderr or p.stdout).strip()[:300]}")
        if why:
            self.bless(a)
        self.restart(a, approved=bool(why))
        self.c.log("fix_applied", task=a["task"], series=s.name, commit=tip[:12])
        self.finish(rows, a, f"applied {tip[:12]} to {s.branch}")

    def restart(self, a: dict, approved: bool = False) -> None:
        """Reset the failure count so the series takes the failed step again."""
        s = xd.Series(self.lab, a["series"], a["branch"])
        xd.ensure_branch(s)
        st = s.load_state()
        st.update(failures=0, halted=None)
        if approved:
            st["protected"] = s.protected_hashes()   # any change here went through the owner's gate
        s.save_state(st)
        xd.Driver(s).commit(f"retry after fix {a['task']}")
