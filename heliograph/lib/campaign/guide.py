"""Owner to-do list: everything waiting on a human, each as numbered, copy-pasteable steps.

``collect`` gathers the items (gates, draft campaigns, parked epics, PAUSE/STOP files) and orders them by what
they unblock. ``render`` prints them. Pure text: it never changes anything. ``gh`` and ``br`` are injectable.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import store

PR_URL_RE = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
BARE_PR_RE = re.compile(r"\bPR\s*#(\d+)", re.I)
BUILD_GATE, CHARTER_GATE = "gate:build-to-deploy", "gate:charter"
KIND_ORDER = {"gate": 0, "draft": 1, "parked": 2, "control": 3, "running": 4}

GhFn = Callable[[list[str]], "str | None"]


def default_gh(args: list[str], cwd: str | Path | None = None) -> str | None:
    """Run ``gh``; None when gh is missing, unauthenticated or the call failed."""
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=30, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


@dataclass
class Item:
    kind: str                       # gate | draft | parked | control
    ref: str                        # gate id / campaign id / epic id
    title: str
    steps: list[str]
    unblocks: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "ref": self.ref, "title": self.title, "unblocks": self.unblocks,
                "steps": self.steps, **{k: v for k, v in self.extra.items() if isinstance(v, (str, int, bool, type(None)))}}


def _issues(x: Any) -> list[dict]:
    if isinstance(x, dict):
        x = x.get("issues", [])
    return list(x or [])


def _one(x: Any) -> dict:
    return (x[0] if isinstance(x, list) and x else x) or {}


def pr_info(gh: GhFn, repo: str | None, n: int | str) -> dict | None:
    """{'state','mergeable','url'} from `gh pr view`; None if gh is unavailable."""
    args = ["pr", "view", str(n), "--json", "state,mergeable,url"] + (["-R", repo] if repo else [])
    out = gh(args)
    if out is None:
        return None
    try:
        d = json.loads(out)
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def resolve_pr_url(gh: GhFn, n: int | str, repo: str | None = None) -> str | None:
    """Turn a bare PR number into its URL via `gh pr view N --json url`."""
    out = gh(["pr", "view", str(n), "--json", "url"] + (["-R", repo] if repo else []))
    try:
        return (json.loads(out or "{}") or {}).get("url")
    except ValueError:
        return None


def _label(labels: list[str], prefix: str) -> str | None:
    for lb in labels or []:
        if lb.startswith(prefix):
            return lb[len(prefix):]
    return None


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _epic_of(g: dict) -> str | None:
    text = (g.get("title") or "") + " " + (g.get("description") or "")
    m = re.search(r"\bpl-[\w-]+?-[a-z0-9]{3,5}\b", text)
    return g.get("parent") or (m.group(0) if m else None)


def _gate_text(g: dict) -> str:
    return "\n".join([g.get("description") or "", g.get("design") or ""]
                     + [c.get("text") or "" for c in g.get("comments") or [] if isinstance(c, dict)])


def build_gate(g: dict, meta: Path, owner: str, gh: GhFn, pr_hint: str | None = None) -> Item:
    gid = g["id"]
    text = _gate_text(g)
    m = PR_URL_RE.search(pr_hint or "")
    if m:
        pr_repo, pr_n = m.group(1), m.group(2)
    else:
        ms = PR_URL_RE.findall(text)
        pr_repo, pr_n = ms[-1] if ms else (None, None)
    slug = _label(g.get("labels") or [], "repo:") or (pr_repo.split("/")[-1] if pr_repo else "<repo>")
    local = f"{meta}/{slug}" if (Path(meta) / slug).is_dir() else slug
    epic = _epic_of(g)
    info = pr_info(gh, pr_repo, pr_n) if pr_n else None
    state = (info or {}).get("state")
    mergeable = (info or {}).get("mergeable")
    desc = _clip(re.sub(r"(?s)^.*?What's being approved\s*", "", g.get("description") or "") or g.get("title", ""), 400)
    steps = [f"Read what it delivers: {desc}"]
    extra: dict[str, Any] = {"gate": gid, "repo": slug, "local_repo": local, "pr": pr_n, "pr_repo": pr_repo,
                             "pr_state": state, "pr_mergeable": mergeable, "epic": epic,
                             "pr_url": f"https://github.com/{pr_repo}/pull/{pr_n}" if pr_n else None}
    if not pr_n:
        steps += [f"No PR is recorded on this gate. Find it: `gh pr list -R <owner>/{slug} --head epic/{epic or '<epic-id>'}`",
                  f"Link it so the next run sees it: `br comments add {gid} --message \"PR <url>\" --actor {owner}`"]
        return Item("gate", gid, g.get("title", gid), steps, extra=extra)
    steps.append(f"Review the change: `gh pr view {pr_n} -R {pr_repo} --web` (browser) or `gh pr diff {pr_n} -R {pr_repo}` (terminal). "
                 f"Check the tests status in the description above.")
    if state == "MERGED":
        steps.append(f"PR #{pr_n} is already merged on GitHub; skip to the next step.")
    elif state == "CLOSED":
        steps.append(f"PR #{pr_n} was CLOSED without merging. Do not approve; ask for a revision (see 'To request changes').")
    elif mergeable == "CONFLICTING":
        steps.append(f"PR #{pr_n} has merge CONFLICTS: do not merge it. The integrator must rebase it first: in the PM session run "
                     f"`/dispatch <integration task of {epic or '<epic-id>'}> --action resume` (find it with `br show {epic or '<epic-id>'}`), "
                     "then come back to this gate.")
    else:
        steps.append(f"Merge it yourself on GitHub (the agent never merges): `gh pr merge {pr_n} -R {pr_repo} --merge` "
                     f"or press Merge on the PR page." + ("" if info else " (gh is unavailable here, so its state could not be checked.)"))
    steps += [f"Update your checkout: `git -C {local} pull --ff-only`",
              f"Approve: `br close {gid} --reason \"approved: <note>\" --actor {owner}`",
              f"To request changes instead: `br comments add {gid} --message \"revise: <what to change>\" --actor {owner}`. "
              "The integrator picks the comment up on the next campaign run, fixes it on the same PR, and re-opens this gate."]
    return Item("gate", gid, g.get("title", gid), steps, extra=extra)


def charter_gate(g: dict, meta: Path, owner: str) -> Item:
    gid = g["id"]
    text = _gate_text(g)
    m = re.search(r"charter/([\w.-]+)", text + " " + (g.get("title") or ""))
    series = m.group(1) if m else "<series>"
    steps = [f"Read the charter diff in the lab repo: `git -C <lab-repo> diff main...charter/{series}` "
             f"(or `git -C <lab-repo> log -p main..charter/{series}`)",
             f"Approve: `br close {gid} --reason \"approved: <note>\" --actor {owner}`. The campaign then runs the epic behind it.",
             f"To request changes: `br comments add {gid} --message \"revise: <what to change>\" --actor {owner}`, leave the gate open; "
             "the architect revises charter/" + series + "."]
    return Item("gate", gid, g.get("title", gid), steps, extra={"gate": gid, "series": series})


def generic_gate(g: dict, owner: str) -> Item:
    gid = g["id"]
    return Item("gate", gid, g.get("title", gid),
                [f"Read it: `br show {gid}`",
                 f"Approve: `br close {gid} --reason \"approved: <note>\" --actor {owner}`",
                 f"To request changes: `br comments add {gid} --message \"revise: <what>\" --actor {owner}`"],
                extra={"gate": gid})


def gate_item(g: dict, meta: Path, owner: str, gh: GhFn, pr_hint: str | None = None) -> Item:
    labels = g.get("labels") or []
    if BUILD_GATE in labels or "build-to-deploy" in (g.get("title") or ""):
        it = build_gate(g, meta, owner, gh, pr_hint)
    elif CHARTER_GATE in labels:
        it = charter_gate(g, meta, owner)
    else:
        it = generic_gate(g, owner)
    it.unblocks = int(g.get("dependent_count") or 0)
    return it


def draft_item(cid: str, camp: dict, st: dict, owner: str) -> Item:
    eps = ", ".join(store.nid(i) for i in camp["items"])
    gate = st.get("gate_id")
    return Item("draft", cid, f"Campaign {cid} awaits approval ({eps})",
                [f"Look at it: `campaign show {cid}` (items: {eps})",
                 f"Approve: `campaign approve {cid} --by {owner}`" + (f" (or close its gate {gate})" if gate else ""),
                 f"Start it: `campaign run {cid}` (foreground) or `nohup campaign run {cid} >> campaigns/{cid}/run.log 2>&1 &`"],
                unblocks=len(camp["items"]), extra={"campaign": cid})


def park_fix(reason: str | None, epic: str, owner: str, retry_parked: bool, kind: str | None = None) -> tuple[str, list[str], bool]:
    """(meaning, steps, retryable). `kind` is the park class (transient | question | review | crash | other)."""
    r = (reason or "").lower()
    resume = f"Resume it in the running campaign: press Retry, or `br comments add {epic} --message \"retry\" --actor {owner}` (Drop: comment `drop`)."
    if kind == "question":
        return ("an agent asked a question and is waiting for your answer",
                ["Press Answer and reply; the campaign re-dispatches the same worker with your answer.",
                 f"Or comment on the blocked task, then the campaign resumes by itself. {resume}"], True)
    if kind == "transient":
        return ("a temporary problem (dispatch, capacity, assignee, git or network); automatic retries ran out",
                ["Fix the cause (see Why), then " + resume[0].lower() + resume[1:]], True)
    if kind == "crash":
        return ("the handler crashed twice", [f"Read the trace: `br comments list {epic}`", resume], True)
    if "usage" in r or "paused" in r or "stopped" in r:
        return ("hit the Claude usage ceiling or was paused", ["Nothing to do: it resumes by itself when usage has room "
                "(or run `campaign resume <id>` if you paused it)."], True)
    if "no pr url" in r:
        return ("the integrator finished but no PR URL was recorded",
                [f"Find the PR: `gh pr list --head epic/{epic}`",
                 f"Link it: `br comments add {epic} --message \"PR https://github.com/<owner>/<repo>/pull/<N>\" --actor {owner}`",
                 "Then the next campaign picks the epic up again (set `retry_parked: true` in .heliograph/campaign.yaml)."], True)
    if "review" in r or "revision" in r or "exhaust" in r:
        return ("the automatic review/revise loop ran out of attempts",
                [f"Read the last review: `br comments list {epic}`",
                 f"Fix by hand or comment what to do: `br comments add {epic} --message \"revise: <what>\" --actor {owner}`",
                 "Then set `retry_parked: true` in .heliograph/campaign.yaml so the next campaign retries it."], True)
    return ("the handler could not finish it", [f"Read why: `br show {epic}` and `br comments list {epic}`",
            "Fix the cause, then set `retry_parked: true` in .heliograph/campaign.yaml to retry."], False)


def camp_sig(cdir: Path, verb: str = "") -> str:
    """State signature that makes a campaign button stale once the campaign moved on."""
    st = store.load_state(cdir)
    ctl = store.control(cdir) or "none"
    if verb in ("s", "p", "u"):       # monitoring buttons only care about the control files
        return ctl
    return f"{st['status']}|{ctl}|{store.is_approved(store.load_campaign(cdir))}"


def park_sig(root: Path, epic: str) -> str | None:
    for cid in store.list_ids(root):
        rec = store.load_state(Path(root) / cid)["items"].get(epic)
        if rec and rec.get("status") in ("parked", "failed", "paused"):
            return f"{rec['status']}|{rec.get('reason')}|{rec.get('kind')}|{rec.get('resumes', 0)}"
    return None


def collect(root: Path, meta: Path, br: Callable[..., Any], gh: GhFn | None, owner: str,
            campaign: str | None = None, retry_parked: bool = False, include_running: bool = False,
            gate_ok: Callable[[dict], bool] | None = None) -> list[Item]:
    gh = gh or default_gh
    items: list[Item] = []
    gate_pr: dict[str, str] = {}
    awaited: dict[str, tuple[str, list[str]]] = {}
    cids = [c for c in store.list_ids(root) if campaign in (None, c)]
    for cid in cids:
        cdir = Path(root) / cid
        camp, st = store.load_campaign(cdir), store.load_state(cdir)
        for it in camp["items"]:
            rec = st["items"].get(store.nid(it), {})
            arts = rec.get("artifacts") or []
            pr = next((a[3:] for a in arts if a.startswith("pr:")), None)
            for a in arts:
                if a.startswith("gate:") and pr:
                    gate_pr[a[5:]] = pr
            if rec.get("status") in ("parked", "failed", "paused"):
                meaning, steps, retry = park_fix(rec.get("reason"), it["epic"], owner, retry_parked, rec.get("kind"))
                task = next((a[5:] for a in arts if a.startswith("task:")), "")
                items.append(Item("parked", store.nid(it), f"{store.nid(it)} {rec['status']} in {cid}: {meaning}",
                                  [f"Why: {_clip(rec.get('reason') or rec.get('summary') or '', 200)}"] + steps,
                                  extra={"campaign": cid, "retryable": retry, "epic": it["epic"], "task": task,
                                         "pkind": rec.get("kind") or "other", "pstatus": rec["status"]}))
        for e in st.get("awaited") or []:   # gates a waiting / halted campaign is held up by, with what each unblocks
            if e.get("gate"):
                awaited[e["gate"]] = (cid, e["unblocks"])
                gate_pr.setdefault(e["gate"], "")
        if st["status"] == "draft":
            items.append(draft_item(cid, camp, st, owner))
        flag = store.control(cdir)
        if flag:
            files = {"paused": "PAUSE", "stopped": "STOP"}[flag]
            items.append(Item("control", cid, f"Campaign {cid} is {flag} ({files} file present)",
                              [f"It holds until you remove the file: `rm campaigns/{cid}/{files}` or `campaign resume {cid}`",
                               f"Resume then continues where it stopped: `campaign run {cid}`"],
                              extra={"campaign": cid, "control": flag}))
        elif include_running and st["status"] == "running" and store.pid_alive(st.get("pid")):
            items.append(Item("running", cid, f"Campaign {cid} is running",
                              [f"Nothing needed. Progress: `campaign status`; to stop starting new items: `campaign pause {cid}`"],
                              extra={"campaign": cid}))
        elif st["status"] == "paused":
            items.append(Item("control", cid, f"Campaign {cid} is paused (usage or an item stopped it)",
                              [f"If the cause is cleared, continue: `campaign run {cid}`"], extra={"campaign": cid, "control": "paused"}))
    try:
        gates = _issues(br("list", "--type", "gate", "--status", "open", "--assignee", owner))
    except Exception:  # noqa: BLE001
        gates = []
    listed = {g["id"] for g in gates}
    for gid in awaited:                      # an awaited gate not assigned to the owner is still the owner's problem
        if gid not in listed:
            try:
                g = _one(br("show", gid))
            except Exception:  # noqa: BLE001
                continue
            if g and g.get("status") != "closed":
                gates.append(g)
    for g in gates:
        try:
            g = _one(br("show", g["id"])) or g
        except Exception:  # noqa: BLE001
            pass
        if campaign and g["id"] not in gate_pr:
            continue
        if gate_ok and not gate_ok(g):
            continue
        it = gate_item(g, Path(meta), owner, gh, gate_pr.get(g["id"]) or None)
        if g["id"] in awaited:
            cid, unblocks = awaited[g["id"]]
            it.steps.append(f"Unblocks in campaign {cid}: {', '.join(unblocks) or 'nothing yet'}")
            it.unblocks = max(it.unblocks, len(unblocks))
            it.extra["unblocks_nodes"] = ", ".join(unblocks)
        items.append(it)
    items.sort(key=lambda i: (-i.unblocks, KIND_ORDER.get(i.kind, 9)))
    return items


def render_item(it: Item, n: int | None = None, steps_only: bool = False) -> str:
    head = f"{n}. " if n else ""
    out = [] if steps_only else [f"{head}[{it.kind}] {it.title}"]
    out += [f"   {i}. {s}" for i, s in enumerate(it.steps, 1)]
    return "\n".join(out)


def render(items: list[Item]) -> str:
    if not items:
        return "Nothing is waiting on you."
    return "\n\n".join(render_item(it, n) for n, it in enumerate(items, 1))


def top(items: list[Item], k: int = 3) -> str:
    lines = []
    items = [i for i in items if i.kind != "running"]
    for n, it in enumerate(items[:k], 1):
        act = next((x for x in it.steps if x.startswith(("Merge", "Approve", "Nothing"))), it.steps[0]) if it.kind == "gate" else it.steps[0]
        lines.append(f"{n}. {it.title}\n   next: {act}")
    more = len(items) - k
    return "\n".join(lines) + (f"\n(+{more} more: `campaign todo`)" if more > 0 else "")
