"""Fix rounds, stop rules and final integration of a `kind:feature` epic (designs/qa-loop/qa-loop.md).

All progress is in features/<id>/state.json under `loop`, saved after every step, so a re-run continues.
Rounds are built by the `build` handler and tested by `campaign.qa.Round`; this module only strings them together.
"""
from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

from sandbox import SandboxError
from sandbox.config import ConfigError
from ledger import default_ledger
from usage import UsageGate, UsageHalt

from .. import charter as fc
from .. import qa
from ..types import Result
from . import build
from .build import GATE_LABEL, PR_RE, TERMINAL_OK, _one
from .experiment import RESEARCHER_LABEL

SERIOUS = ("blocker", "major")
MAX_ROUNDS = 10  # `stop.max_rounds` overrides; the same default as experiments
MINOR_ROUNDS = 2  # fix rounds for minor findings alone, per feature; `stop.minor_rounds` overrides
DEFER_MIN_H = 1.0  # a minor finding may be deferred only if fixing it takes at least this long
_DEFER = re.compile(r"^DEFER (\S+) (\d+(?:\.\d+)?) ?h:(.*)$", re.M)


class Loop:
    def __init__(self, feature, approved: dict):
        self.f, self.ctx, self.id = feature, feature.ctx, feature.epic_id
        self.meta = Path(self.ctx.meta_repo)
        self.doc = fc.validate(feature.dir, self.meta)
        self.approved = approved
        self.branch = f"feature/{self.id}"
        self.exhausted: str | None = None
        self.st = self.read().get("loop") or {}
        for key, empty in (("history", []), ("findings", []), ("choices", []), ("epics", {}), ("quiet", 0),
                           ("extra", 0), ("step", "build"),
                           ("minor_rounds", 0), ("deferred", {})):
            self.st.setdefault(key, empty)

    # -- state -------------------------------------------------------------
    def read(self) -> dict:
        path = self.f.dir / "state.json"
        return json.loads(path.read_text()) if path.is_file() else {}

    def save(self) -> None:
        state = {**self.read(), "loop": self.st}  # QA writes this file too
        tmp = self.f.dir / "state.tmp"
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        tmp.replace(self.f.dir / "state.json")

    def git(self, repo: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.meta / repo), *args], capture_output=True, text=True)

    # -- stops -------------------------------------------------------------
    def diffs(self) -> str:
        return "; ".join(f"git -C {r} diff main...{self.branch}" for r in self.doc["repos"])

    def stopped(self, why: str, kind: str = "review"):
        report = self.st.get("report") or "no QA report yet"
        return self.f.park(f"feature {self.id} parked: {why}. No PR opened. Report: {report}. "
                           f"See the changes: {self.diffs()}", kind=kind)

    def give_up(self, why: str):
        self.st["halted"] = {"why": why, "approved": self.approved}
        self.save()
        return self.stopped(why)

    def check_stop(self) -> None:
        stop, history = self.doc["stop"], self.st["history"]
        halted = self.st.get("halted")
        if halted:
            if halted["approved"] == self.approved:
                raise self.stopped(halted["why"])
            del self.st["halted"]  # re-chartered
        max_rounds = stop.get("max_rounds", MAX_ROUNDS)
        if len(history) >= max_rounds + self.st["extra"]:
            raise self.give_up(f"max_rounds ({max_rounds}) reached")
        best, flat = None, 0
        for n in history[self.st.get("since", 0):]:
            if n == 0:  # nothing serious open: a later regression starts a new count
                best, flat = None, 0
            else:
                best, flat = (n, 0) if best is None or n < best else (best, flat + 1)
        if history and history[-1] and flat >= stop["plateau_rounds"]:
            raise self.give_up(f"plateau: {flat} rounds without fewer open serious findings")

    # -- budget ------------------------------------------------------------
    def budget_ctx(self):
        """One budget for the whole feature: the charter's `usage`, on top of the campaign's own gate."""
        if not self.doc.get("usage"):
            return self.ctx
        clock = {k: v for k, v in (("now", self.ctx.now), ("sleep", self.ctx.sleep)) if v}
        gate = UsageGate(self.f.dir / "usage.json", self.doc["usage"], log=self.ctx.log, ledger=default_ledger(),
                         **clock)

        def checked(call):
            def run(*args):
                try:
                    gate.wait_for_room()
                    return call(*args) if call else None
                except UsageHalt as exc:
                    self.exhausted = str(exc)
                    raise
            return run

        return dataclasses.replace(self.ctx, usage_gate=checked(self.ctx.usage_gate),
                                   usage_lease=checked(self.ctx.usage_lease) if self.ctx.usage_lease else None)

    # -- build -------------------------------------------------------------
    def identity(self, role: str) -> str:
        chosen = self.f.cfg.get(f"{role}_identity")
        if chosen:
            return chosen
        for d in sorted((self.meta / ".claude" / "agents").glob("*")):
            if role in build._roles_of(self.meta, d.name):
                return d.name
        raise self.f.park(f"no identity holds the {role} role (birth one, then resume)")

    def create(self, title: str, kind: str, parent: str, labels: list[str], description: str,
               assignee: str | None = None) -> str:
        slug = next((l for l in self.f.epic.get("labels") or [] if l.startswith("initiative:")), None)
        args = ["create", title, "--type", kind, "--priority", "1", "--parent", parent,
                "--labels", ",".join(labels + ([slug] if slug else [])), "--description", description]
        if assignee:
            args += ["--assignee", assignee]
        if self.f.pm:
            args += ["--actor", self.f.pm]
        return _one(self.f.br(*args))["id"]

    def brief(self, repo: str) -> str:
        """The engineer's instructions. Hidden acceptance cases (protected/hidden/) are behaviour only."""
        d = self.doc
        lines = [f"Feature {self.id}, repo {repo}.", "", "## Goal", d["goal"].strip(), "", "## Behaviour required"]
        lines += [f"- {c['id']}: {c['behaviour']}" for c in d["acceptance"] if c.get("repo") in (None, repo)]
        lines += ["", f"Off limits: {d.get('off_limits', [])}", f"Already decided: {d.get('decisions', [])}",
                  "Write tests. Pick minor choices yourself and record each in a comment."]
        built = [i["item"] for i in fc.items(d) if i["cases"]]
        if built:
            lines += ["", "## Design items in this build (a design review checks each one)"] + [f"- {i}" for i in built]
        mine = [x for x in self.st["findings"] if x.get("repo") in (None, repo)]
        if mine:
            lines += ["", "## Open findings to fix (add a test for each)"]
        for x in mine:
            lines.append(f"- [{x['severity']}] {x['id']}: expected {x.get('expected', 'the behaviour above')}"
                         + (f"; observed {x['observed']}" if x.get("observed") else ""))
            if x.get("screenshot"):
                lines.append(f"  Screenshot: {x['screenshot']}")
            if x.get("check"):  # a visible acceptance case
                lines.append(f"  Check: {self.f.dir / x['check']}\n  Output (tail):\n```\n{x.get('output', '')}\n```")
            script = self.f.dir / "protected" / "found" / str(x.get("script"))
            if x.get("script") and script.is_file():  # found by QA: the engineer may see it
                lines.append(f"  Reproduction:\n```\n{script.read_text(errors='replace')[:3000]}\n```")
        if any(x["severity"] == "minor" for x in mine):
            lines += ["", "Fix minor findings too. You may defer one only if it is minor in effect AND large in effort "
                          f"(at least {DEFER_MIN_H:g} h):", "comment on your task one line per finding, "
                          "`DEFER <finding-id> <hours>h: <reason>`. Blocker and major findings cannot be deferred."]
        return "\n".join(lines)

    def deferrals(self, task: str, repo: str) -> None:
        """Take the engineer's `DEFER` lines: minor findings of this round only, with a reason and a large estimate."""
        mine = {x["id"]: x for x in self.st["findings"] if x.get("repo") in (None, repo)}
        for c in self.f.comments(self.f.reload_task(task)):
            for fid, hours, why in _DEFER.findall(c.get("text") or ""):
                x, why = mine.get(fid), why.strip()
                if not x:
                    continue
                refused = ("only minor findings can be deferred" if x["severity"] != "minor" else
                           "no reason given" if not why else
                           f"under {DEFER_MIN_H:g} h is not a large effort" if float(hours) < DEFER_MIN_H else None)
                if refused:
                    note = f"deferral of {fid} refused: {refused}"
                    if note not in self.st["choices"]:
                        self.st["choices"].append(note)
                else:
                    self.st["deferred"][fid] = {"hours": float(hours), "reason": why}

    def build_round(self) -> None:
        n = len(self.st["history"]) + 1
        repos = list(self.doc["repos"])
        if self.st["findings"]:  # fix rounds only touch repos with findings
            named = {x.get("repo") for x in self.st["findings"]}
            repos = repos if None in named else [r for r in repos if r in named]
        ctx = self.budget_ctx()
        for repo in repos:
            ids = self.st["epics"].setdefault(repo, {})
            if not ids.get("epic"):
                block = f"```campaign\nbase: {self.branch}\nmode: feature\ncost: {{build_h: 1}}\n```"
                ids["epic"] = self.create(f"{self.id} round {n}: {repo}", "epic", self.id,
                                          ["kind:round", "phase:build", f"repo:{repo}"], block)
                self.save()
            for key, role, title, text in (
                    ("eng", "engineer", "build", self.brief(repo)),
                    ("int", "integrator", "integrate", f"Review and test epic/{ids['epic']}, then merge it into "
                     f"{self.branch} in {repo}. Feature mode: open NO PR and file NO gate.")):
                if not ids.get(key):
                    ids[key] = self.create(f"{title} {self.id} round {n}: {repo}", "task", ids["epic"],
                                           [f"role:{role}", f"repo:{repo}"], text, self.identity(role))
                    if key == "int":
                        self.f.br("dep", "add", ids["int"], ids["eng"], json=False)
                    self.save()
            if not ids.get("built"):
                r = build.run(ids["epic"], ctx)
                if self.exhausted:
                    raise self.give_up(f"budget exhausted: {self.exhausted}")
                if r.status != "done":
                    if r.kind == "question":  # not remembered: an answer lets a resume continue
                        raise self.stopped(f"unanswered question: {r.reason}", "question")
                    raise build._Exit(r)
                self.deferrals(ids["eng"], repo)
                ids["built"] = True
                self.save()
        self.st["step"] = "qa"
        self.save()

    # -- QA ----------------------------------------------------------------
    def qa_round(self) -> None:
        ctx = self.budget_ctx()
        try:
            if ctx.usage_gate:
                ctx.usage_gate()
            round_ = qa.Round(self.meta, self.id)
            r = round_.run()
        except UsageHalt as exc:
            raise self.give_up(f"budget exhausted: {exc}")
        except (qa.RoundError, ConfigError, SandboxError) as e:
            raise self.f.park(f"QA round could not run (not counted): {e}", retry=True, kind="transient")
        cases = {c["id"]: c for c in self.doc["acceptance"]}
        findings = []
        for x in r["open"]:
            if x["id"] in cases:
                case, output = cases[x["id"]], x.get("observed", "")
                x = {k: x[k] for k in ("id", "severity", "repo")} | {"expected": case["behaviour"]}
                if PurePosixPath(case["check"]).parts[:2] != ("protected", "hidden"):  # else it gives the check away
                    x |= {"check": case["check"], "output": output}
            side = self.f.dir / "protected" / "found" / f"{x['id']}.json"
            if side.is_file():  # carries the reproduction's file name, expected and observed
                x = json.loads(side.read_text())
            findings.append(x)
        findings += [{"id": f"metric-{m['name']}-{m['input']}", "severity": "major",
                      "expected": f"{m['name']} for input {m['input']} at most {m['max']}",
                      "observed": str(m["value"])} for m in r["metrics"] if not m["ok"]]
        new = any(x["severity"] in SERIOUS for x in r["new"])
        serious = [x for x in findings if x["severity"] in SERIOUS]
        minor = [x for x in findings if x["severity"] == "minor"]
        fix = [x for x in minor if x["id"] not in self.st["deferred"]]
        if fix and not serious:  # a round for minor findings alone: bounded, and outside max_rounds
            if self.st["minor_rounds"] < self.doc["stop"].get("minor_rounds", MINOR_ROUNDS):
                self.st["minor_rounds"] += 1
                self.st["extra"] += 1
            else:
                fix = []
        findings = serious + fix
        if r.get("review"):
            if "coverage" not in self.st:  # the first review widens the set: start the plateau count again
                self.st["since"] = len(self.st["history"])
            self.st["coverage"] = r["review"]["items"]
        self.st["commits"] = r["commits"]  # what `sandbox up <feature-id>` deploys
        self.st.update(findings=findings, quiet=0 if new else self.st["quiet"] + 1, epics={},
                       report=str(round_.dir / "report.md"),
                       minor=[x["id"] for x in minor])
        self.st["history"].append(len(serious))
        self.st["choices"] += r["explore"].get("notes", [])
        if r["passed"] and not findings and self.st["quiet"] >= self.doc["stop"]["quiet_rounds"]:
            self.st["step"] = "final"
        else:  # passed but not yet quiet: explore again, nothing to build
            self.st["step"] = "build" if findings else "qa"
        self.save()

    # -- final integration -------------------------------------------------
    def merge_main(self) -> bool:
        """Merge main into each feature branch; True if the code changed (or a conflict needs a round)."""
        changed = False
        for repo in self.doc["repos"]:
            if self.git(repo, "merge-base", "--is-ancestor", "main", self.branch).returncode == 0:
                continue
            with tempfile.TemporaryDirectory() as tmp:
                wt = str(Path(tmp) / "wt")
                p = self.git(repo, "worktree", "add", "-q", wt, self.branch)
                if p.returncode != 0:
                    raise self.f.park(f"cannot check out {self.branch} in {repo}: {p.stderr.strip()}")
                p = subprocess.run(["git", "-C", wt, "merge", "--no-edit", "main"], capture_output=True, text=True)
                if p.returncode != 0:
                    subprocess.run(["git", "-C", wt, "merge", "--abort"], capture_output=True)
                self.git(repo, "worktree", "remove", "--force", wt)
            if not changed:
                self.st["extra"] += 1  # the re-test after a moved main is not one of max_rounds
            changed = True
            if p.returncode != 0:
                self.st["findings"].append({"id": f"merge-conflict-{repo}", "severity": "blocker", "repo": repo,
                                            "expected": f"main merged into {self.branch} (conflicts today)"})
        return changed

    def open_prs(self) -> dict[str, str]:
        tid = self.st.get("final_task")
        if not tid:
            text = (f"Final integration of feature {self.id}. For each repo ({', '.join(self.doc['repos'])}): push "
                    f"{self.branch} and open one PR to main (reuse an open one). Comment one line per repo, `PR <repo> <url>`. main is "
                    "already merged in. File NO gate and do not merge. Then set ready_for_merge.")
            tid = self.st["final_task"] = self.create(f"final integration {self.id}", "task", self.id,
                                                      ["role:integrator"], text, self.identity("integrator"))
            self.save()
        task = self.f.reload_task(tid)
        if task.get("status") not in TERMINAL_OK:
            self.f.do_dispatch(task, self.f.pick_action(task))
            self.f.wait_for(tid, TERMINAL_OK)
        prs = {}
        for c in self.f.comments(self.f.reload_task(tid)):
            for line in (c.get("text") or "").splitlines():
                words, url = line.split(), PR_RE.search(line)
                if url and len(words) > 1 and words[0] == "PR" and words[1] in self.doc["repos"]:
                    prs[words[1]] = url.group(0)
        missing = [r for r in self.doc["repos"] if r not in prs]
        if missing:
            raise self.f.park(f"{tid} recorded no PR for: {', '.join(missing)}", kind="review")
        return prs

    def coverage(self) -> str:
        """The charter's coverage table with each item's status from the last design review."""
        marks = {i["n"]: i for i in self.st.get("coverage", [])}
        rows = []
        for i in fc.items(self.doc):
            m = marks.get(i["n"], {})
            status = m.get("status", "not reviewed") if i["cases"] else fc.NOT_BUILT
            rows.append(f"| {i['n']} | {fc.cell(i['item'])} | {', '.join(i['cases']) or '-'} | {status} | "
                        f"{fc.cell(m.get('reason') or '')} |")
        if not rows:
            return "none (the charter has no coverage table)"
        return "\n".join(["| # | Design item | Case | Status | Note |", "|---|---|---|---|---|", *rows])

    def file_gate(self, prs: dict[str, str]) -> str:
        report = Path(self.st["report"])
        sandbox = [f"### {r}\n```diff\n{d}\n```" for r in self.doc["repos"] if (d := self.git(
            r, "diff", f"main...{self.branch}", "--", ".heliograph/sandbox.yaml").stdout)]
        order = "\n".join(f"{i}. {r}: {prs[r]}" for i, r in enumerate(self.doc["repos"], 1))
        deferred = "".join(f"\n- {i}: {d['hours']:g} h, {d['reason']}" for i, d in self.st["deferred"].items()
                           if i in self.st.get("minor", []))
        text = (f"## What's being approved\n\nMerge feature {self.id} into main, in this order (not atomic: stop at "
                f"the first failure and tell the owner):\n{order}\n\n## Design coverage\n\n{self.coverage()}\n\n## QA report and metrics\n\n"
                f"{report.read_text() if report.is_file() else report}\n"
                f"Open minor findings: {self.st.get('minor') or 'none'}\n"
                f"Deferred minor findings: {deferred or 'none'}\n"
                f"Choices recorded: {self.st['choices'] or 'none'}\n"
                f"Sandbox config changes: {chr(10).join(sandbox) or 'none'}\n"
                f"Try it: `sandbox up {self.id}`; remove it: `sandbox down {self.id}`\n\n"
                "## How to respond\n\nClose with --reason \"approved: ...\" to merge, or \"revise: <findings>\" "
                "for another round.")
        slug_labels = [GATE_LABEL] + [f"repo:{r}" for r in self.doc["repos"]]
        gid = self.create(f"Gate: build-to-deploy — {self.id}", "gate", self.id, slug_labels, text,
                          self.f.cfg["gate_assignee"])
        self.f.log("gate_filed", gate=gid, kind="build-to-deploy")
        return gid

    def close_finished(self) -> None:
        """Close the charter task and the built rounds: nothing else does, and open work keeps the feature epic
        open after its merge. A round with unfinished work stays open."""
        def shown(issue: dict) -> list[dict]:
            return [self.f.show(d["id"]) for d in issue.get("dependents") or []
                    if d.get("dependency_type") == "parent-child"]

        why = f"finished: part of feature {self.id}, which passed QA"
        for child in shown(self.f.show(self.id)):
            labels = child.get("labels") or []
            done: list[dict] = []
            if "kind:round" in labels and child.get("status") != "closed":
                tasks = shown(child)
                if tasks and all(t.get("status") in TERMINAL_OK for t in tasks):
                    # the engineer's task first: the integrator's depends on it
                    done = [*sorted(tasks, key=lambda t: "role:integrator" in (t.get("labels") or [])), child]
            elif RESEARCHER_LABEL in labels and child.get("status") == "ready_for_merge":
                done = [child]
            try:
                for issue in done:
                    if issue.get("status") != "closed":
                        self.f.br("close", issue["id"], "--reason", why, "--actor", self.f.pm or "campaign", json=False)
            except Exception as e:  # noqa: BLE001 - the epic then stays open, which `todo` reports
                self.f.log("close_failed", issue=child.get("id"), error=str(e))

    def final(self) -> Result | None:
        """The finished Result, or None to go round again."""
        self.close_finished()
        gid = self.st.get("gate")
        if not gid:
            if self.merge_main():
                self.st["step"] = "build" if self.st["findings"] else "qa"
                self.st.pop("final_task", None)
                self.save()
                return None
            prs = self.open_prs()
            gid = self.st["gate"] = self.file_gate(prs)
            self.st["prs"] = prs
            self.save()
        g = self.f.show(gid)
        if g.get("status") != "closed":
            raise self.f.park(f"awaiting {GATE_LABEL} {gid}", artifacts=[f"gate:{gid}"], retry=True)
        why = (g.get("close_reason") or "").strip()
        if why.lower().startswith("approved"):
            arts = [f"pr:{u}" for u in self.st["prs"].values()] + [f"gate:{gid}", f"base:{self.branch}"]
            return Result("done", f"feature {self.id} passed QA; {gid} approved", None, arts, self.f.cost())
        if not why.lower().startswith("revise"):
            raise self.f.park(f"{gid} closed without approved:/revise:")
        text = why.partition(":")[2].strip()
        self.st.update(step="build", quiet=0, extra=len(self.st["history"]), since=len(self.st["history"]),
                       minor_rounds=0, findings=[{"id": f"owner-{gid}", "severity": "major", "expected": text}])
        del self.st["gate"]
        self.st.pop("final_task", None)
        self.save()
        return None

    def run(self) -> Result:
        while True:
            self.f.check_control()
            if self.st["step"] == "final":
                done = self.final()
                if done:
                    return done
                continue
            if not self.st["epics"]:  # a round already under way is finished before the rules apply
                self.check_stop()
            if self.st["step"] == "build":
                self.build_round()
            else:
                self.qa_round()
