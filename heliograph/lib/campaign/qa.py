"""One QA round (designs/qa-loop/qa-loop.md, "QA" and "Metrics"), runnable by hand against an approved charter:

    PYTHONPATH=heliograph/lib python3 -m campaign.qa round FEATURE_ID [--meta DIR] [--ref REF]

deploy -> run cases and earlier reproductions -> explore (agent) -> confirm -> metrics.json + report.md -> tear down.
The handler, not the agent, decides what passes and what counts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

import yaml

from sandbox import Sandbox, SandboxError
from sandbox.config import ConfigError

from . import charter as fc

SEVERITIES = ("blocker", "major", "minor")
CONFIRM_RUNS = 3
STATUSES = ("met", "partial", "missing")
CASE_DIR = "/tmp/hg-qa"
_METRIC = re.compile(r"^METRIC (\S+) (\S+) (-?\d+(?:\.\d+)?)\s*$", re.M)
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,60}$")
ROLE = Path(__file__).resolve().parents[2] / "roles" / "qa.yaml"


def slug(finding_id: str) -> str:
    """The id without the rNN- prefix it was recorded under."""
    return re.sub(r"^(r\d+-)+", "", finding_id)


def rank(severity: str) -> int:
    return len(SEVERITIES) - SEVERITIES.index(severity)


class RoundError(RuntimeError):
    """The round could not be run; it does not count."""


def _load(path: Path, default):
    return json.loads(path.read_text()) if path.is_file() else default


def _save(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def approved_charter(feature: Path, meta: Path) -> tuple[dict, dict]:
    """(charter, state). Refuses an unapproved or changed charter, or changed found reproductions."""
    state = _load(feature / "state.json", {})
    approved = (state.get("charter") or {}).get("hashes")
    if not approved:
        raise RoundError(f"{feature.name} has no approved charter (gate:charter)")
    doc = fc.validate(feature, meta)
    now = fc.hashes(feature, meta)
    found = {p.relative_to(feature).as_posix(): _sha(p) for p in (feature / "protected" / "found").glob("*")}
    for was, is_ in ((approved, now), (state.get("found", {}), found)):
        changed = sorted(k for k in was.keys() | is_.keys() if was.get(k) != is_.get(k))
        if changed:
            raise RoundError(f"changed since approval: {', '.join(changed)}")
    return doc, state


def run_check(sb, script: Path) -> dict:
    """Copy one script into the sandbox, run it from /work, remove it. Exit 0 passes."""
    dest = f"{CASE_DIR}/{script.name}"
    body = script.read_bytes()
    interpreter = "" if body.startswith(b"#!") else ("python3 " if script.suffix == ".py" else "sh ")
    put = sb.backend.put(sb.instance, dest, body)
    if put.returncode != 0:
        raise RoundError(f"could not copy {script.name} into the sandbox")
    start = time.monotonic()
    try:
        p = sb.run(["sh", "-c", f"HG_RESULTS=/results {interpreter}{shlex.quote(dest)}; rc=$?; rm -rf {CASE_DIR}; exit $rc"])
        code, out = p.returncode, p.stdout + p.stderr
    except SandboxError as e:  # a hang is a failure of the case
        code, out = 124, str(e)
    return {"exit": code, "seconds": round(time.monotonic() - start, 3), "output": out[-4000:]}


class Round:
    def __init__(self, meta: Path, feature_id: str, ref: str | None = None, agent=None, sandbox=Sandbox):
        self.meta, self.feature = Path(meta).resolve(), Path(meta).resolve() / "features" / feature_id
        self.id, self.ref = feature_id, ref or f"feature/{feature_id}"
        self.agent, self.sandbox = agent or run_agent, sandbox

    def targets(self) -> list[tuple[str, str]]:
        return [(r, p) for r, spec in self.doc["repos"].items() for p in fc.profiles(spec)]

    def open(self, repo: str, profile: str, stage: str):
        """A fresh sandbox; use as a context manager, then deploy()."""
        return self.sandbox(self.meta / repo, profile=profile, commit=self.commits[repo],
                            results_dir=self.dir / "results" / stage / f"{repo}-{profile}")

    def logs(self, sb, stage: str, repo: str, profile: str) -> None:
        if sb.profile.commands.get("logs"):
            p = sb.run(sb.profile.commands["logs"])
            (self.dir / f"server-{stage}-{repo}-{profile}.log").write_text(p.stdout + p.stderr)

    def cases(self) -> list[dict]:
        repos = {r: fc.profiles(s) for r, s in self.doc["repos"].items()}
        out = []
        for c in self.doc["acceptance"]:
            repo, profile = fc.target(c, repos)
            out.append({"id": c["id"], "kind": "acceptance", "repo": repo, "profile": profile,
                        "script": self.feature / c["check"], "severity": "blocker"})
        for side in sorted((self.feature / "protected" / "found").glob("*.json")):
            f = json.loads(side.read_text())
            out.append({"id": f["id"], "kind": "found", "repo": f["repo"], "profile": f["profile"],
                        "script": side.parent / f["script"], "severity": f["severity"]})
        return out

    def run_cases(self) -> list[dict]:
        results, cases = [], self.cases()
        for repo, profile in self.targets():
            todo = [c for c in cases if (c["repo"], c["profile"]) == (repo, profile)]
            while todo:  # a hung case uses up its sandbox, so the rest get a fresh one
                with self.open(repo, profile, "cases") as sb:
                    sb.deploy()
                    while todo:
                        c = todo.pop(0)
                        r = run_check(sb, c["script"])
                        results.append({**{k: c[k] for k in ("id", "kind", "repo", "profile", "severity")}, **r})
                        if r["exit"] == 124:
                            break
                    else:
                        self.logs(sb, "cases", repo, profile)
        return results

    def session(self, stage: str, work: Path, limits: dict, prompt: str) -> float | None:
        """Run an agent against a fresh sandbox of every target; it probes through `work`/probe.json."""
        open_ = []
        try:
            ssh = {}
            for repo, profile in self.targets():
                sb = self.open(repo, profile, stage)
                sb.__enter__()
                open_.append((sb, repo, profile))
                sb.deploy()
                ssh[f"{repo}:{profile}"] = {"ssh": sb.backend.ssh_command(sb.instance), "env": sb.instance.env}
            _save(work / "probe.json", {**limits, "count": 0, "targets": ssh})
            cost = self.agent(prompt, work)
            for sb, repo, profile in open_:
                self.logs(sb, stage, repo, profile)
        finally:
            for sb, _, _ in reversed(open_):
                sb.__exit__(None, None, None)
        return cost

    def limits(self) -> dict:
        return {"max_probes": 40, "patience": 15, **self.doc.get("explore", {})}

    def review(self) -> dict | None:
        """The design review: an agent marks every in-scope coverage item met, partial or missing."""
        todo = [i for i in fc.items(self.doc) if i["cases"]]
        if not todo or any(c["kind"] == "acceptance" and c["exit"] != 0 for c in self.results):
            return None
        work = self.dir / "review"
        work.mkdir()
        limits = self.limits()
        limits["patience"] = limits["max_probes"]  # there are no findings to restart the count
        design = "".join(f"\n## Design document {d}\n{(self.meta / d).read_text(errors='replace')}\n" for d in self.doc.get("design", []))
        table = "\n".join(f"{i['n']}. {i['item']} (cases: {', '.join(i['cases'])})" for i in todo)
        prompt = f"""You are the design reviewer for feature {self.id}. Its acceptance cases pass. Compare what was built
with the design: a passing case does not show that an item is complete.

{self.rules("sandbox-only", "fix-nothing")}
## Goal
{self.doc['goal'].strip()}
{design}
## Items to mark
{table}

## How to look
Each probe runs one command in a sandbox, from /work (the deployed code and the running system):
    {self.probe_command(work)} <repo:profile> -- <command...>
Targets: {self.target_names()}. At most {limits['max_probes']} probes.

## What to write
{work}/review.json, with one entry for every item above:
{{"items": [{{"n": <item number>, "status": "met|partial|missing", "reason": "what you checked; what is lacking",
  "repo": "the repo that lacks it, if only one"}}]}}
"""
        cost = self.session("review", work, limits, prompt)
        try:
            marks = {m["n"]: m for m in json.loads((work / "review.json").read_text())["items"]}
            rows = []
            for i in todo:
                m = marks[i["n"]]
                status, reason = m["status"], str(m.get("reason") or "").strip()
                if status not in STATUSES or (status != "met" and not reason):
                    raise ValueError(f"item {i['n']} needs a status of {STATUSES} and, unless met, a reason")
                repo = m.get("repo") if m.get("repo") in self.doc["repos"] else None
                rows.append({**i, "status": status, "reason": reason, "repo": repo})
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise RoundError(f"the design review did not mark every item: {e!r}") from e
        return {"items": rows, "cost_usd": cost}

    def usability(self, reported: list) -> tuple[list[dict], list[dict]]:
        """(accepted, rejected): judgements, so no reproduction; each needs a screenshot from this round."""
        real, accepted, rejected, seen = fc.real_profiles(self.doc), [], [], set()
        for f in reported:
            ok = (isinstance(f, dict) and isinstance(f.get("id"), str) and _ID.match(f["id"]) and f["id"] not in seen
                  and f.get("severity") in SEVERITIES and str(f.get("observed") or "").strip()
                  and (f.get("repo"), f.get("profile")) in self.targets()
                  and real.get(f["repo"], f["profile"]) == f["profile"] and isinstance(f.get("screenshot"), str))
            shot = (self.dir / f["screenshot"]).resolve() if ok else None
            if ok and shot.is_file() and shot.is_relative_to(self.dir / "results" / "explore"):
                seen.add(f["id"])
                accepted.append({"id": f"ux-{f['id']}", "repo": f["repo"], "profile": f["profile"],
                                 "severity": "minor" if f["severity"] == "minor" else "major",
                                 "expected": "a usable screen (navigation, readability)",
                                 "observed": str(f["observed"])[:2000], "screenshot": str(shot)})
            else:
                rejected.append({"finding": f, "reason": "usability: needs a screenshot from a real-data profile "
                                                         "where the repo has one"})
        return accepted, rejected

    def explore(self) -> dict:
        limits = self.limits()
        (self.dir / "repro").mkdir()
        _save(self.dir / "findings.json", {"findings": [], "notes": []})
        cost = self.session("explore", self.dir, limits, self.prompt(limits))
        try:
            report = json.loads((self.dir / "findings.json").read_text())
            findings, notes = list(report["findings"]), list(report.get("notes", []))
            usability = list(report.get("usability", []))
        except (ValueError, KeyError, TypeError) as e:
            raise RoundError(f"the QA agent left an unreadable findings.json: {e}") from e
        return {"findings": findings, "usability": usability, "notes": notes, "cost_usd": cost,
                "probes": _load(self.dir / "probe.json", {}).get("count", 0), **limits}

    def rules(self, *names: str) -> str:
        role = yaml.safe_load(ROLE.read_text())
        return "\n".join(f"### {d['name']}\n{d['content']}" for d in role["directives"] if not names or d["name"] in names)

    def probe_command(self, work: Path) -> str:
        return f"PYTHONPATH={shlex.quote(str(ROLE.parents[1] / 'lib'))} python3 -m campaign.qa probe {shlex.quote(str(work))}"

    def target_names(self) -> str:
        return ", ".join(f"{r}:{p}" for r, p in self.targets())

    def prompt(self, limits: dict) -> str:
        real = ", ".join(f"{r}:{p}" for r, p in fc.real_profiles(self.doc).items())
        return f"""You are the QA agent for feature {self.id}. Try to break the deployed system.

{self.rules()}
## Charter
{(self.feature / 'charter.yaml').read_text()}
## How to probe
Each probe runs one command in a sandbox, from /work:
    {self.probe_command(self.dir)} <repo:profile> -- <command...>
Targets: {self.target_names()}. Stdin is passed through.
{self.recorded()}Limits: at most {limits['max_probes']} probes; stop after {limits['patience']} in a row with nothing new.
Try empty, malformed and very large inputs, repeated and concurrent use, restarts, failing dependencies and
upgrade from existing data. Screenshots and logs appear under {self.dir}/results/explore/; read them.
Browser scripts use `from hg_browser import page` (profiles with image heliograph/browser).

## Usability
Where there is a user interface, also judge it as its user would: take screenshots and read them, follow the
navigation to each thing the goal names, check that text and data are readable and not cut off or overlapping.
Real data: {real or "no repo declares a real-data profile; use what there is"}. Judge a repo with a real-data profile there.

## What to write
Put reproduction scripts (.sh or .py) in {self.dir}/repro/. Keep {self.dir}/findings.json up to date:
{{"findings": [{{"id": "short-slug", "severity": "blocker|major|minor", "repo": "...", "profile": "...",
  "script": "name in repro/", "expected": "...", "observed": "...", "why": "charter line or defect",
  "probe": <number of the probe that found it>, "same_as": "only for an already recorded bug: its id"}}],
 "usability": [{{"id": "short-slug", "severity": "major|minor", "repo": "...", "profile": "...",
  "screenshot": "path under {self.dir}/results/explore/", "observed": "what a user cannot find or read"}}],
 "notes": ["debatable things, choices you made"]}}
"""

    def records(self) -> list[dict]:
        """Sidecars of the reproductions in protected/found/."""
        return [json.loads(p.read_text()) for p in sorted((self.feature / "protected" / "found").glob("*.json"))]

    def recorded(self) -> str:
        """The prompt section naming the bugs already on record. Acceptance checks are named by id only."""
        lines = [f"- {c['id']}: acceptance case, fails now" for c in self.results
                 if c["kind"] == "acceptance" and c["exit"] != 0]
        fails = {c["id"] for c in self.results if c["exit"] != 0}
        lines += [f"- {r['id']} [{r['severity']}] {r['repo']}:{r['profile']}, "
                  f"{'fails now' if r['id'] in fails else 'passes now'}: expected {str(r.get('expected'))[:200]}; "
                  f"observed {str(r.get('observed'))[:200]}" for r in self.records()]
        if not lines:
            return ""
        return ("## Already recorded\nDo not report these again. Report one only if it is more severe than recorded, or "
                "passes now and you can still\nreproduce it; then set \"same_as\" to its id. Give a different bug a "
                "different id.\n" + "\n".join(lines) + "\n")

    def merge(self, confirmed: list[dict], state: dict) -> tuple[list[dict], list[dict], list[dict]]:
        """(new, recurred, repeats): each bug is recorded once.

        A report is the same bug as a record of its repo when `same_as`, its slug or its script matches. A matching
        record whose reproduction passed this round is rerun first: if it still fails now and then, it is the same bug
        come back (`recurred`); if it passes every time, it does not cover the report, which is then recorded."""
        results = {c["id"]: c for c in self.results}
        found = self.feature / "protected" / "found"
        records, new, recurred, repeats = self.records(), [], [], []

        def same(f, ref, body, other, script):
            return f["repo"] == other["repo"] and (ref == other["id"] or slug(f["id"]) == slug(other["id"])
                                                   or script.read_bytes() == body)

        for f in confirmed:
            f = dict(f)
            ref = f.pop("same_as", None)
            body = (self.dir / "repro" / f["script"]).read_bytes()
            case = next((c for c in self.results if c["kind"] == "acceptance" and c["exit"] != 0
                         and c["repo"] == f["repo"] and c["id"] in (ref, f["id"])), None)
            if case:
                repeats.append({"finding": f, "reason": f"already recorded as {case['id']}"})
                continue
            twin = next((n for n in new if same(f, ref, body, n, self.dir / "repro" / n["script"])), None)
            if twin:
                twin["severity"] = max(twin["severity"], f["severity"], key=rank)
                repeats.append({"finding": f, "reason": f"reported twice, as {twin['id']}"})
                continue
            matches = [r for r in records if same(f, ref, body, r, found / r["script"])]
            old = next((r for r in matches if results.get(r["id"], {}).get("exit", 0) != 0), None)
            for r in matches if old is None else []:
                with self.open(r["repo"], r["profile"], f"recheck/{r['id']}") as sb:
                    sb.deploy()
                    runs = [run_check(sb, found / r["script"]) for _ in range(CONFIRM_RUNS)]
                failing = [x for x in runs if x["exit"] != 0]
                if failing:
                    old = r
                    recurred.append({**{k: r[k] for k in ("id", "severity", "repo", "profile")},
                                     "observed": failing[-1]["output"][-2000:],
                                     "failure_rate": round(len(failing) / len(runs), 2)})
                    break
            if old is None:
                new.append(f)
                continue
            repeats.append({"finding": f, "reason": f"already recorded as {old['id']}"})
            if rank(f["severity"]) > rank(old["severity"]):
                old["severity"] = f["severity"]
                side = found / f"{old['id']}.json"
                _save(side, old)
                state.setdefault("found", {})[side.relative_to(self.feature).as_posix()] = _sha(side)
                for x in [results.get(old["id"]), *recurred]:
                    if x and x["id"] == old["id"]:
                        x["severity"] = f["severity"]
        return new, recurred, repeats

    def confirm(self, reported: list[dict]) -> tuple[list[dict], list[dict]]:
        """Rerun each reproduction on a fresh sandbox of the current commits."""
        confirmed, rejected, groups, seen = [], [], {}, set()
        for f in reported:
            script = f.get("script") if isinstance(f, dict) else None
            path = self.dir / "repro" / str(script)
            ok = (isinstance(script, str) and PurePosixPath(script).name == script and path.is_file()
                  and not path.is_symlink() and f.get("severity") in SEVERITIES
                  and (f.get("repo"), f.get("profile")) in self.targets()
                  and isinstance(f.get("id"), str) and _ID.match(f["id"]) and f["id"] not in seen)
            if ok:
                seen.add(f["id"])
                groups.setdefault((f["repo"], f["profile"]), []).append((f, path))
            else:
                rejected.append({"finding": f, "reason": "malformed, or no reproduction"})
        for (repo, profile), items in groups.items():
            for f, path in items:
                with self.open(repo, profile, f"confirm/{f['id']}") as sb:
                    sb.deploy()
                    runs = [run_check(sb, path) for _ in range(CONFIRM_RUNS)]
                fails = sum(r["exit"] != 0 for r in runs)
                if fails:
                    confirmed.append({**f, "failure_rate": round(fails / len(runs), 2)})
                else:
                    rejected.append({"finding": f, "reason": "did not reproduce"})
        return confirmed, rejected

    def keep(self, confirmed: list[dict], state: dict) -> None:
        """Add confirmed reproductions to protected/found/ and pin their hashes."""
        found = self.feature / "protected" / "found"
        found.mkdir(exist_ok=True)
        for f in confirmed:
            name = f"r{self.n:02d}-{f['id']}"
            script = name + Path(f["script"]).suffix
            shutil.copyfile(self.dir / "repro" / f["script"], found / script)
            f["id"] = name
            _save(found / f"{name}.json", {**f, "script": script})
            for p in (found / script, found / f"{name}.json"):
                state.setdefault("found", {})[p.relative_to(self.feature).as_posix()] = _sha(p)
        _save(self.feature / "state.json", state)

    def score(self, cases: list[dict]) -> list[dict]:
        rounds = self.feature / "rounds"
        before = _load(rounds / f"{self.n - 1:02d}" / "metrics.json", {}).get("metrics", [])
        previous = {(m["name"], m["input"], m["profile"], m["host"]): m["value"] for m in before}
        limits = {m["name"]: m.get("max", {}) for m in self.doc.get("metrics", [])}
        on_real = {m["name"] for m in self.doc.get("metrics", []) if m.get("measured_on") == "real"}
        real = fc.real_profiles(self.doc)
        out = []
        for c in cases:
            for name, cls, value in _METRIC.findall(c["output"]):
                top = {str(k): v for k, v in limits.get(name, {}).items()}.get(cls)
                if name in on_real and real.get(c["repo"]) != c["profile"]:
                    top = None  # reported, but the limit is for the real profile
                m = {"name": name, "input": cls, "value": float(value), "repo": c["repo"],
                     "profile": c["profile"], "host": platform.node(), "max": top}
                m["ok"] = top is None or m["value"] <= top
                m["previous"] = previous.get((name, cls, c["profile"], m["host"]))
                out.append(m)
        # A limit with no measurement has not been shown to hold.
        for name, tops in limits.items():
            for cls, top in tops.items():
                if not any((m["name"], m["input"]) == (name, str(cls)) and m["max"] is not None for m in out):
                    out.append({"name": name, "input": str(cls), "value": None, "max": top, "ok": False,
                                "profile": None, "host": platform.node()})
        return out

    def run(self) -> dict:
        self.doc, state = approved_charter(self.feature, self.meta)
        self.commits = {}
        for repo in self.doc["repos"]:
            p = subprocess.run(["git", "-C", str(self.meta / repo), "rev-parse", "--verify", f"{self.ref}^{{commit}}"],
                               capture_output=True, text=True)
            if p.returncode != 0:
                raise RoundError(f"no commit {self.ref} in {repo}")
            self.commits[repo] = p.stdout.strip()
        rounds = self.feature / "rounds"
        rounds.mkdir(exist_ok=True)
        self.n = 1 + max((int(d.name) for d in rounds.iterdir() if d.name.isdigit()), default=0)
        self.dir = rounds / f"{self.n:02d}"
        self.dir.mkdir()
        cases = self.results = self.run_cases()
        review = self.review()
        explored = self.explore()
        usability, unusable = self.usability(explored.pop("usability"))
        confirmed, rejected = self.confirm(explored.pop("findings"))
        confirmed, recurred, repeats = self.merge(confirmed, state)
        rejected += repeats + unusable
        self.keep(confirmed, state)
        failed = [{"id": c["id"], "severity": c["severity"], "repo": c["repo"], "profile": c["profile"],
                   "observed": c["output"][-2000:]} for c in cases if c["exit"] != 0]
        metrics = self.score(cases)
        once = {}  # one entry per bug, also where earlier rounds recorded one several times; the most severe stays
        found = {c["id"] for c in cases if c["kind"] == "found"} | {f["id"] for f in recurred}
        for f in failed + recurred:
            key = (f["repo"], slug(f["id"])) if f["id"] in found else f["id"]
            if key not in once or rank(f["severity"]) > rank(once[key]["severity"]):
                once[key] = f
        gaps = [{"id": f"design-{i['n']}", "severity": "major", "expected": f"design item: {i['item']}",
                 "observed": f"{i['status']}: {i['reason']}", **({"repo": i["repo"]} if i["repo"] else {})}
                for i in (review or {}).get("items", []) if i["status"] != "met"]
        open_ = list(once.values()) + confirmed + usability + gaps
        result = {"round": self.n, "commits": self.commits, "host": platform.node(), "metrics": metrics,
                  "cases": cases, "open": open_, "new": confirmed + usability, "review": review, "rejected": rejected, "explore": explored,
                  "passed": not any(f["severity"] != "minor" for f in open_) and all(m["ok"] for m in metrics)}
        _save(self.dir / "metrics.json", result)
        (self.dir / "report.md").write_text(report(self.id, result))
        return result


def report(feature_id: str, r: dict) -> str:
    lines = [f"# QA round {r['round']}: {feature_id}", "", f"Result: {'passed' if r['passed'] else 'not passed'}",
             "Commits: " + ", ".join(f"{k} {v[:10]}" for k, v in r["commits"].items()),
             f"Cases: {sum(c['exit'] == 0 for c in r['cases'])}/{len(r['cases'])} passed",
             f"Exploration: {r['explore']['probes']} probes, cost ${r['explore']['cost_usd']}", "", "## Open"]
    for f in r["open"]:
        rate = f.get("failure_rate", 1)
        where = f"{f.get('repo') or 'any repo'}" + (f":{f['profile']}" if f.get("profile") else "")
        lines.append(f"- [{f['severity']}] {f['id']} ({where})"
                     + (f", intermittent: fails {rate:.0%}" if rate < 1 else "")
                     + (f", found at probe {f['probe']}" if f.get("probe") else ""))
    review = r.get("review")
    lines += ["", "## Design review"] + ([f"- {i['n']}. {i['status']}: {i['item']}"
                                          + (f" ({i['reason']})" if i["reason"] else "") for i in review["items"]]
                                         + [f"Cost ${review['cost_usd']}"] if review else ["- not run"])
    lines += ["", "## Metrics"] + [f"- {m['name']} {m['input']} [{m['profile']}]: {m['value']} "
                                   f"(previous {m.get('previous')}, max {m['max']})" for m in r["metrics"]]
    lines += ["", "## Notes"] + [f"- {n}" for n in r["explore"]["notes"]]
    lines += [f"- not counted ({x['reason']}): {json.dumps(x['finding'])[:200]}" for x in r["rejected"]]
    return "\n".join(lines) + "\n"


def run_agent(prompt: str, round_dir: Path) -> float | None:
    """The QA agent: `claude -p` in an empty directory, so no project instructions or notes are loaded."""
    role = yaml.safe_load(ROLE.read_text())
    with tempfile.TemporaryDirectory() as cwd:
        p = subprocess.run(["claude", "-p", "--model", role["model"], "--output-format", "json",
                            "--max-budget-usd", str(role["max_budget_usd"]), "--add-dir", str(round_dir),
                            "--allowedTools", "Bash,Read,Write,Edit"],
                           input=prompt, cwd=cwd, capture_output=True, text=True, timeout=3600)
    (round_dir / "agent.log").write_text(p.stdout + p.stderr)
    try:
        out = json.loads(p.stdout)
    except ValueError:
        out = {}
    if p.returncode != 0 and out.get("subtype") != "error_max_budget_usd":
        raise RoundError(f"the QA agent failed ({p.returncode}); see {round_dir / 'agent.log'}")
    return out.get("total_cost_usd")


def probe(round_dir: Path, target: str, argv: list[str]) -> int:
    """One exploratory command, counted against max_probes and patience."""
    import fcntl

    with open(round_dir / "probe.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = _load(round_dir / "probe.json", None)
        found = _load(round_dir / "findings.json", {}).get("findings", [])
        last = max((f.get("probe", 0) for f in found if isinstance(f.get("probe"), int)), default=0)
        if st["count"] >= st["max_probes"] or st["count"] - min(last, st["count"]) >= st["patience"]:
            print("qa: exploration is over (max_probes or patience reached); write findings.json", file=sys.stderr)
            return 3
        t = st["targets"].get(target)
        if not t or not argv:
            print(f"qa: usage: probe DIR <{'|'.join(st['targets'])}> -- command", file=sys.stderr)
            return 2
        st["count"] += 1
        _save(round_dir / "probe.json", st)
    print(f"qa: probe {st['count']}/{st['max_probes']}", file=sys.stderr)
    env = [f"{k}={v}" for k, v in t["env"].items()]
    return subprocess.run([*t["ssh"], f"cd /work && exec {shlex.join(['env', *env, *argv])}"]).returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="qa")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("round", help="run one QA round against an approved charter")
    r.add_argument("feature")
    r.add_argument("--meta", default=".")
    r.add_argument("--ref", help="what to deploy (default: feature/<id>)")
    p = sub.add_parser("probe", help="(QA agent) run one counted command in a sandbox")
    p.add_argument("dir")
    p.add_argument("target")
    p.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    if a.cmd == "probe":
        return probe(Path(a.dir), a.target, a.command[1:] if a.command[:1] == ["--"] else a.command)
    try:
        round_ = Round(Path(a.meta), a.feature, a.ref)
        result = round_.run()
    except (RoundError, fc.CharterError, ConfigError, SandboxError) as e:
        print(f"qa: {e}", file=sys.stderr)
        return 2
    print(f"{'passed' if result['passed'] else 'not passed'}: {round_.dir / 'report.md'}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
