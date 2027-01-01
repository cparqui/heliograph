"""Owner to-do list: everything waiting on a human, each as numbered, copy-pasteable steps.

``collect`` gathers the items (gates, draft campaigns, parked epics, PAUSE/STOP files) and orders them by what
they unblock. ``render`` prints them. Pure text: it never changes anything. ``gh`` and ``br`` are injectable.
"""
from __future__ import annotations

import fcntl
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import outcome, store
from .config import initiatives
from channels import describe
from channels.view import HOW_TO_ANSWER, gate_kind
from ops.gates import PR_URL_RE, approve_merged, close_merged_epics

BARE_PR_RE = re.compile(r"\bPR\s*#(\d+)", re.I)
BUILD_GATE, CHARTER_GATE = "gate:build-to-deploy", "gate:charter"
KIND_ORDER = {"gate": 0, "unclosed": 1, "draft": 1, "parked": 2, "control": 3, "running": 4}

GhFn = Callable[[list[str]], "str | None"]


def default_gh(args: list[str], cwd: str | Path | None = None) -> str | None:
    """Run ``gh``; None when gh is missing, unauthenticated or the call failed."""
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=30, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def approve_merged_gates(br: Callable[..., Any], gh: GhFn | None = None, initiatives: Any = None,
                         meta: Path | None = None, closed: list[tuple[dict, str]] | None = None) -> list:
    """`ops.gates.approve_merged` with this machine's `gh`, limited to `initiatives` when given; then close the build
    epics whose gates are approved and merged. `closed` collects (gate, epic id) for each epic closed."""
    gh, wanted = gh or default_gh, lambda g: in_scope(g, initiatives)
    approved = approve_merged(br, gh, wanted, meta)
    epics = close_merged_epics(br, gh, wanted, meta)
    if closed is not None:
        closed.extend(epics)
    return approved


def gate_initiatives(g: dict) -> set[str]:
    return {str(l)[len("initiative:"):] for l in (g.get("labels") or []) if str(l).startswith("initiative:")}


def in_scope(g: dict, initiatives: Any) -> bool:
    """The one scope predicate: a gate counts only if it carries `initiative:<x>` with x in the set ("*" = all)."""
    if not initiatives or "*" in initiatives:
        return True
    return bool(gate_initiatives(g) & set(initiatives))


def scope_initiatives(meta: Path, cfg: dict | None = None) -> list[str]:
    """Initiatives the owner's lists cover: channels.yaml `initiatives`, else the campaign config's `initiative`, else all."""
    try:
        import yaml
        v = (yaml.safe_load((Path(meta) / ".heliograph" / "channels.yaml").read_text()) or {}).get("initiatives")
        if isinstance(v, str):
            v = [v]
        if v:
            return [str(x) for x in v]
    except Exception:  # noqa: BLE001 - no channels config: fall through
        pass
    return initiatives(cfg) or ["*"]


DEAD_STATUSES = ("closed", "tombstone", "deleted")


class Beads:
    """Cached, failure-tolerant view of beads issues: `lookup` for describe, `status` for the resolved-item filter."""

    def __init__(self, br: Callable[..., Any]):
        self.br, self.cache = br, {}

    def lookup(self, iid: str) -> dict | None:
        if iid not in self.cache:
            try:
                got = _one(self.br("show", iid))
            except Exception:  # noqa: BLE001 - beads down or unknown id: unknown, never fatal
                got = None
            self.cache[iid] = got if isinstance(got, dict) and got else None
        return self.cache[iid]

    def closed(self, iid: str) -> bool:
        """True only when beads answers and says the epic is no longer open; unknown is not closed."""
        issue = self.lookup(iid)
        return bool(issue) and str(issue.get("status") or "") in DEAD_STATUSES


def camp_in_scope(camp: dict, beads: "Beads", initiatives: list[str] | None) -> bool:
    """A campaign of another initiative is out; one whose initiative cannot be told is kept (gates are scoped strictly)."""
    if not initiatives or "*" in initiatives:
        return True
    ini = describe.initiative_of(camp, beads.lookup)
    return ini is None or ini in initiatives


def done_elsewhere(root: Path, epic: str, here: str) -> bool:
    """The epic's own node finished in another campaign."""
    for cid in store.readable_ids(root):
        if cid == here:
            continue
        cdir = Path(root) / cid
        recs = store.load_state(cdir)["items"]
        for n in store.load_campaign(cdir)["items"]:
            if n["epic"] == epic and store.is_epic_node(n) and recs.get(store.nid(n), {}).get("status") == "done":
                return True
    return False


def runner_alive(st: dict) -> bool:
    return st.get("status") in ("running", "waiting", "paused") and store.pid_alive(st.get("pid"))


def annotate(camp: dict, st: dict, beads: "Beads", actor: str) -> dict:
    """A copy of the state as it is NOW: a stopped item the owner already acted on reads as queued (driver rule),
    a running item says since when, and nothing reads as running without a live runner."""
    from .driver import owner_marker
    if not describe.is_current(st):
        return st
    alive = runner_alive(st)
    recs = st.get("items") or {}
    views = describe._views(camp, st)
    busy = next((v for v in views if v.get("status") == "in_progress"), None) if alive else None
    out = dict(recs)
    for v in views:
        nid = store.nid(v)
        rec = recs.get(nid) or {}
        if rec.get("status") in store.STOPPED_ITEM:
            act = owner_marker(beads.br, actor, v["epic"], rec)
            if not act:
                continue
            what = "change" if act[0] == "changed" else act[0]
            if not alive:
                words = f"{what} recorded, but the campaign is not running"
            else:
                words = f"{what} queued" + (f", waiting for {describe.item_label(busy, beads.lookup)}" if busy else "")
            out[nid] = {**rec, "status": "queued", "words": words}
        elif rec.get("status") == "in_progress":
            if alive:
                since = describe.parse_iso(rec.get("started"))
                out[nid] = {**rec, "since": describe.fmt_when(since) if since else ""}
            else:
                out[nid] = {**rec, "status": "interrupted", "words": "interrupted, not running"}
    return {**st, "items": out}


def _run_started(cdir: Path) -> float | None:
    """When the latest run-epic in this directory began, from its decision log."""
    try:
        lines = (cdir / "decisions.jsonl").read_text().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("kind") == "run_epic":
            return describe.parse_iso(e.get("at"))
    return None


def outside_runs(root: Path, beads: "Beads", initiatives: list[str] | None = None) -> list[str]:
    """`run-epic` runs in progress right now: their directory's lock is held."""
    out = []
    for cdir in sorted(Path(root).glob("epic-*")):
        try:
            with open(cdir / ".lock") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    continue                      # nobody holds it: finished or died
                except OSError:
                    since = _run_started(cdir)
        except OSError:
            continue
        epic = cdir.name[len("epic-"):]
        if not camp_in_scope({"items": [{"epic": epic}]}, beads, initiatives):
            continue
        name = describe.item_label({"id": epic, "epic": epic}, beads.lookup)
        out.append(f"{name}: fix run outside the campaign" + (f" since {describe.fmt_when(since)}" if since else ""))
    return out


def live_lines(root: Path, br: Callable[..., Any], initiatives: list[str] | None, actor: str) -> list[str]:
    """What is running, and what is queued behind it, from live state."""
    beads = Beads(br)
    running, queued, up_next = [], [], []
    cur = [(c, s) for c, s in current_campaigns(root, br, initiatives) if s.get("status") != "draft"]
    for camp, st in cur:
        for v in describe._views(camp, annotate(camp, st, beads, actor)):
            status = v.get("status") or "pending"
            name = describe.item_label(v, beads.lookup)
            if status == "queued":
                queued.append(f"- {name}: {v['words']}")
            elif status == "in_progress" and "since" in v:
                since = f" since {v['since']}" if v["since"] else ""
                running.append(f"- {name}: {describe.describe_words(v, beads.lookup)}{since}")
            elif status == "retry_wait" and v.get("told") and runner_alive(st):   # a fix is under way
                running.append(f"- {name}: {v['told']}")
            elif status in ("pending", "retry_wait") and not describe._is_gate(v) and runner_alive(st):
                up_next.append(name)
    running += [f"- {line}" for line in outside_runs(root, beads, initiatives)]
    out = []
    if not any(runner_alive(s) for _, s in cur):
        out.append("The campaign is not running.")
    if running:
        out.append("Running now\n" + "\n".join(running))
    if up_next:
        queued.append(f"- Then: {', '.join(dict.fromkeys(up_next))}")
    if queued:
        out.append("Queued\n" + "\n".join(queued))
    return out


def question_of(rec: dict) -> str | None:
    """The agent's question, IN FULL (line breaks kept), when the stop reason is a QUESTION comment, else None.
    The leading `QUESTION:` / `QUESTION (...):` preamble is stripped; the numbered list and proposed defaults stay."""
    for text in (rec.get("reason"), rec.get("summary")):
        m = re.search(r"QUESTION\b(?:[ \t]*\([^)\n]*\))?[ \t]*:?[ \t]*(.+)", str(text or ""), re.S)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return None


def is_question(rec: dict) -> bool:
    return rec.get("kind") == "question"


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
        steps.append(f"Merge it yourself on GitHub (the agent never merges; merging approves this gate): `gh pr merge {pr_n} -R {pr_repo} --merge` "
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
             "the researcher revises charter/" + series + "."]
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
    elif gate_kind(g) == "charter":
        it = charter_gate(g, meta, owner)
    else:
        it = generic_gate(g, owner)
        it.steps.insert(1, HOW_TO_ANSWER[gate_kind(g)])
    it.unblocks = int(g.get("dependent_count") or 0)
    return it


def gate_notes(it: Item, g: dict, br: Callable[..., Any]) -> Item:
    """Say when the tracker would refuse the approval, and when an input did not meet its goal."""
    blockers = outcome.approval_blockers(br, g)
    if blockers:
        it.extra["blocked"] = blockers
        it.steps = [outcome.blocked_words(blockers) if s.startswith("Approve:") else s for s in it.steps]
    elif waits := outcome.deferred_blockers(br, g):
        it.steps = [s.replace(f"br close {g['id']} ", f"br close {g['id']} --force ") for s in it.steps]
        it.steps.insert(min(1, len(it.steps)), "You can approve this now. The work behind it still waits for "
                        + ", ".join(waits) + ".")
    note = outcome.unmet_inputs(br, g.get("parent") or _epic_of(g))
    if note:
        it.extra["note"] = note
        it.steps.insert(min(1, len(it.steps)), note)
    return it


def draft_item(cid: str, camp: dict, st: dict, owner: str) -> Item:
    eps = ", ".join(store.nid(i) + (f" {i['hours']:g} h" if i.get("hours") else "") for i in camp["items"])
    if camp.get("total_hours") is not None:
        eps += f"; about {camp['total_hours']:g} h in total"
    gate = st.get("gate_id")
    return Item("draft", cid, f"A new campaign awaits your approval ({_plural(len(camp['items']), 'step')})",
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


def _age(cid: str) -> list:
    """Sort key: c-20261220-10 is newer than c-20261220-3."""
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", cid)]


def resolve_ref(root: Path, ref: str) -> tuple[str, dict] | None:
    """(campaign, record) that `ref` means now: the newest running/waiting/paused campaign holding it, else the newest
    campaign with a record of it. Older campaigns' leftovers never win. The record is {} if not started there yet."""
    newest = None
    for cid in sorted(store.readable_ids(root), key=_age, reverse=True):
        cdir = Path(root) / cid
        try:
            st = store.load_state(cdir)
            rec = st["items"].get(ref)
            if st.get("status") in ("running", "waiting", "paused"):
                if rec is not None or any(store.nid(i) == ref for i in store.load_campaign(cdir)["items"]):
                    return cid, rec or {}
        except Exception:  # noqa: BLE001 - one unreadable campaign must not hide the others
            continue
        if rec is not None and newest is None:
            newest = cid, rec
    return newest


def park_sig(root: Path, ref: str) -> str | None:
    """Signature of the ref's stopped record, so a button goes stale once it moved on."""
    found = resolve_ref(root, ref)
    rec = found[1] if found else {}
    if rec.get("status") in ("parked", "failed", "paused"):
        return f"{rec['status']}|{rec.get('reason')}|{rec.get('kind')}|{rec.get('resumes', 0)}"
    return None


def is_current_state(st: dict) -> bool:
    return st.get("status") == "draft" or describe.is_current(st)


def gate_title(g: dict, epic: str | None, beads: "Beads") -> str:
    """The gate in words: 'Approve the build of E1: Phase 0 build'. Never the gate id."""
    labels = g.get("labels") or []
    what = {"build": "the build of", "plan": "the plan for", "charter": "the charter for",
            "feature-charter": "the feature charter for", "series-change": "a series change for",
            "plan-to-design": "moving from plan to design for", "design": "the design for",
            "design-to-build": "moving from design to build for"}.get(gate_kind(g))
    if epic and what:
        name = describe.item_label({'id': epic, 'epic': epic}, beads.lookup) if beads.lookup(epic) else "this work"
        return f"Approve {what} {name}"
    if gate_kind(g) == "campaign":
        return "Approve the next campaign"
    t = describe.clean_title(g.get("title") or "")
    return t if t and t != g["id"] else "A gate needs your decision"


def _dropped(br: Callable[..., Any], root: Path, ref: str, owner: str, actor: str) -> bool:
    from ops.parks import acted      # ops.parks imports this module
    return acted(br, root, ref, owner, actor) == "drop"


def unclosed_epics(camp: dict, st: dict, beads: "Beads") -> list[dict]:
    """The `awaited` entries of a campaign that wait on nothing but an epic being closed: its node is done, its gate
    (if any) is answered, and the tracker still has the epic open."""
    nodes = {store.nid(n): n for n in camp["items"]}
    out = []
    for e in st.get("awaited") or []:
        n, rec = nodes.get(e.get("node")), st["items"].get(e.get("node")) or {}
        if n is None or not store.is_epic_node(n) or rec.get("status") not in ("done", "resolved"):
            continue
        epic = beads.lookup(n["epic"])
        if not epic or beads.closed(n["epic"]):
            continue
        kids = {a[6:] for a in rec.get("artifacts") or [] if a.startswith("child:")}
        if any(m["epic"] in kids and not beads.closed(m["epic"])
               and (st["items"].get(k) or {}).get("status") not in ("done", "resolved") for k, m in nodes.items()):
            continue                # an umbrella: its child epics in this campaign are reported as themselves
        gate = beads.lookup(e["gate"]) if e.get("gate") else None
        if e.get("gate") and (not gate or gate.get("status") != "closed"):
            continue                # the gate itself is what waits for the owner
        out.append(e)
    return out


def unclosed_items(camp: dict, st: dict, cid: str, beads: "Beads", owner: str) -> list[Item]:
    items = []
    for e in unclosed_epics(camp, st, beads):
        epic = e["epic"]
        label = describe.item_label({"id": epic, "epic": epic}, beads.lookup)
        held = list(dict.fromkeys(describe.item_label({"id": n, "epic": n.split("#")[0]}, beads.lookup)
                                  for n in e["unblocks"]))
        items.append(Item("unclosed", epic, f"{label}: finished but still open, so the campaign waits",
                          [f"Check what is still open under it (its PR merged?): `br show {epic}`",
                           f"If the work is done, close its tasks, then: `br close {epic} --reason \"done\" --actor {owner}`",
                           f"Unblocks: {', '.join(held)}"],
                          unblocks=len(e["unblocks"]), extra={"campaign": cid, "current": True, "epic": epic}))
    return items


def collect(root: Path, meta: Path, br: Callable[..., Any], gh: GhFn | None, owner: str,
            campaign: str | None = None, retry_parked: bool = False, include_running: bool = False,
            gate_ok: Callable[[dict], bool] | None = None, initiatives: list[str] | None = None) -> list[Item]:
    """Everything waiting on the owner. Items carry `extra['current']` (belongs to a running/waiting/paused/draft
    campaign). Resolved items (epic closed, finished in another campaign, dropped or already retried) are never listed;
    with `initiatives` other projects' campaigns and gates are left out."""
    gh = gh or default_gh
    beads = Beads(br)
    from . import config
    try:
        actor = config.load(meta).get("actor", "campaign")
    except Exception:  # noqa: BLE001
        actor = "campaign"
    items: list[Item] = []
    gate_pr: dict[str, str] = {}
    gate_camp: dict[str, str] = {}               # gate -> current campaign that owns it
    gate_epic: dict[str, str] = {}
    awaited: dict[str, tuple[str, list[str]]] = {}
    cur_epics: dict[str, set[str]] = {}
    cids = [c for c in store.readable_ids(root) if campaign in (None, c)]
    for cid in cids:
        cdir = Path(root) / cid
        camp, st = store.load_campaign(cdir), store.load_state(cdir)
        if not camp_in_scope(camp, beads, initiatives):
            continue
        current = is_current_state(st)
        if current:
            st = annotate(camp, st, beads, actor)
            cur_epics[cid] = {n["epic"] for n in camp["items"]}
        for it in camp["items"]:
            rec = st["items"].get(store.nid(it), {})
            arts = rec.get("artifacts") or []
            pr = next((a[3:] for a in arts if a.startswith("pr:")), None)
            for a in arts:
                if a.startswith("gate:"):
                    if pr:
                        gate_pr[a[5:]] = pr
                    if current:
                        gate_camp[a[5:]] = cid
                        gate_epic[a[5:]] = it["epic"]
            if rec.get("status") == "queued":
                label = describe.item_label({**it, **rec}, beads.lookup)
                items.append(Item("parked", store.nid(it), f"{label}: {rec['words']}", ["Nothing needed."],
                                  extra={"campaign": cid, "current": True, "queued": True, "label": label}))
            if rec.get("status") in ("parked", "failed"):      # a usage pause resumes by itself: not stopped
                epic = it["epic"]
                if beads.closed(epic) or done_elsewhere(root, epic, cid) \
                        or (resolve_ref(root, store.nid(it)) or (cid,))[0] != cid:
                    continue                      # resolved: closed or finished in another campaign
                if st.get("status") in ("done", "rejected") and _dropped(br, root, store.nid(it), owner, actor):
                    continue                      # no runner is left to take the drop up: it counts at once
                meaning, steps, retry = park_fix(rec.get("reason"), epic, owner, retry_parked, rec.get("kind"))
                q = question_of(rec)
                task = next((a[5:] for a in arts if a.startswith("task:")), "")
                label = describe.item_label({**it, **rec}, beads.lookup)
                asked = rec.get("kind") == "question"
                if asked:
                    q = q or str(rec.get("reason") or rec.get("summary") or "").strip() or "The agent asked a question (no text recorded)."
                bug = rec.get("kind") == "crash"
                if bug:
                    meaning = "a bug in the campaign code; retrying will not help until it is fixed"
                why = "waiting for your answer" if asked else meaning if bug else \
                    describe.short_reason(rec.get("reason") or rec.get("summary")) or meaning
                items.append(Item("parked", store.nid(it), f"{label}: {why}",
                                  ([f"The agent asks:\n{q}"] if asked else
                                   [f"Why: {meaning if bug else _clip(rec.get('reason') or rec.get('summary') or '', 200)}"]) + steps,
                                  extra={"campaign": cid, "retryable": retry, "epic": epic, "current": current, "status": rec["status"], "bug": bug,
                                         "reason_line": why, "question": q if asked else None, "label": label, "meaning": meaning,
                                         "task": task, "pkind": rec.get("kind") or "other", "pstatus": rec["status"]}))
        for e in st.get("awaited") or []:   # gates a waiting / halted campaign is held up by, with what each unblocks
            if e.get("gate"):
                awaited[e["gate"]] = (cid, e["unblocks"])
                gate_pr.setdefault(e["gate"], "")
                if current:
                    gate_camp[e["gate"]] = cid
                    if e.get("epic"):
                        gate_epic.setdefault(e["gate"], e["epic"])
        if current:
            items += unclosed_items(camp, st, cid, beads, owner)
        if st["status"] == "draft":
            d = draft_item(cid, camp, st, owner)
            d.extra["current"] = True
            items.append(d)
        flag = store.control(cdir)
        if flag and current:
            files = {"paused": "PAUSE", "stopped": "STOP"}[flag]
            items.append(Item("control", cid, f"Campaign {cid} is {flag} ({files} file present)",
                              [f"It holds until you remove the file: `rm campaigns/{cid}/{files}` or `campaign resume {cid}`",
                               f"Resume then continues where it stopped: `campaign run {cid}`"],
                              extra={"campaign": cid, "control": flag, "current": True}))
        elif include_running and st["status"] == "running" and store.pid_alive(st.get("pid")):
            items.append(Item("running", cid, f"Campaign {cid} is running",
                              [f"Nothing needed. Progress: `campaign status`; to stop starting new items: `campaign pause {cid}`"],
                              extra={"campaign": cid, "current": True}))
        elif st["status"] == "paused":
            items.append(Item("control", cid, f"Campaign {cid} is paused (usage or an item stopped it)",
                              [f"If the cause is cleared, continue: `campaign run {cid}`"],
                              extra={"campaign": cid, "control": "paused", "current": True}))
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
    all_cur = {e for es in cur_epics.values() for e in es}
    for g in gates:
        try:
            g = _one(br("show", g["id"])) or g
        except Exception:  # noqa: BLE001
            pass
        if g.get("status") == "closed":
            continue
        if campaign and g["id"] not in gate_pr:
            continue
        if gate_ok and not gate_ok(g):
            continue
        if initiatives and not in_scope(g, initiatives):
            continue
        epic = gate_epic.get(g["id"]) or _epic_of(g)
        it = gate_notes(gate_item(g, Path(meta), owner, gh, gate_pr.get(g["id"]) or None), g, br)
        it.title = gate_title(g, epic, beads)
        it.extra["current"] = g["id"] in gate_camp or bool(epic and epic in all_cur)
        it.extra["campaign"] = gate_camp.get(g["id"])
        it.extra["delivers"] = _delivers(g)
        if g["id"] in awaited:
            cid, unblocks = awaited[g["id"]]
            names = list(dict.fromkeys(describe.item_label({"id": n, "epic": n.split("#")[0]}, beads.lookup) for n in unblocks))
            it.steps.append(f"Unblocks: {', '.join(names) or 'nothing yet'}")
            it.unblocks = max(it.unblocks, len(unblocks))
            it.extra["unblocks_nodes"] = ", ".join(unblocks)
        items.append(it)
    items.sort(key=lambda i: (-i.unblocks, KIND_ORDER.get(i.kind, 9)))
    return items


def _delivers(g: dict) -> str:
    return _clip(re.sub(r"(?s)^.*?What's being approved\s*", "", g.get("description") or "") or "", 400)


@dataclass
class Todo:
    needs: list[Item]            # section 1: open gates (and drafts / holds) of the current campaign
    stopped: list[Item]          # section 2: parked or failed in the current campaign
    old: list[Item]              # section 3: parked or failed in earlier campaigns (counted, listed by /parked)
    other_gates: int = 0         # open owner gates not tied to the current campaign (see /gates)
    has_current: bool = False
    live: list[str] = field(default_factory=list)   # running / queued / not running, as blocks of text


def current_campaigns(root: Path, br: Callable[..., Any], initiatives: list[str] | None = None) -> list[tuple[dict, dict]]:
    """(campaign, state) of every running / waiting / paused / draft campaign in scope."""
    beads = Beads(br)
    out = []
    for cid in store.readable_ids(root):
        try:
            camp, st = store.load_campaign(Path(root) / cid), store.load_state(Path(root) / cid)
        except Exception:  # noqa: BLE001 - one unreadable campaign must not hide the others
            continue
        if not is_current_state(st):
            continue
        if not camp_in_scope(camp, beads, initiatives):
            continue
        out.append((camp, st))
    return out


def sections(items: list[Item], has_current: bool) -> Todo:
    """Split `collect` output: campaign-first. Without a current campaign every in-scope gate is shown."""
    needs, other = [], 0
    items = [i for i in items if not i.extra.get("queued")]     # already acted on: listed under Queued
    for i in items:
        if i.kind in ("draft", "control", "unclosed"):
            needs.append(i)
        elif i.kind == "gate":
            if i.extra.get("current") or not has_current:
                needs.append(i)
            else:
                other += 1
    asked = [i for i in items if i.kind == "parked" and i.extra.get("current") and i.extra.get("question")]
    needs += asked                       # a question is the owner's to answer, not a stopped item
    stopped = [i for i in items if i.kind == "parked" and i.extra.get("current") and not i.extra.get("question")]
    stopped.sort(key=lambda i: bool(i.extra.get("bug")))
    old = [i for i in items if i.kind == "parked" and not i.extra.get("current")]
    return Todo(needs, stopped, old, other, has_current)


def build_todo(root: Path, meta: Path, br: Callable[..., Any], gh: GhFn | None, owner: str, initiatives: list[str] | None = None,
               retry_parked: bool = False, gate_ok: Callable[[dict], bool] | None = None) -> Todo:
    items = collect(root, meta, br, gh, owner, None, retry_parked, False, gate_ok, initiatives)
    from . import config
    try:
        actor = config.load(meta).get("actor", "campaign")
    except Exception:  # noqa: BLE001
        actor = "campaign"
    t = sections(items, bool(current_campaigns(root, br, initiatives)))
    t.live = live_lines(root, br, initiatives, actor)
    return t


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _epic_kinds(views: list[dict], lookup: Callable[..., Any], lines: list[str]) -> str:
    """What the epics after the first are, by kind: `2 builds, 1 plan` (never a bare number)."""
    kinds: dict[str, int] = {}
    seen = 0
    for vs in describe._epics(views):
        w = describe._epic_words(vs, views, lookup)
        if not w or w == "done":
            continue
        seen += 1
        if seen == 1:
            continue
        st, _, _, main = describe._parts(vs)
        k = st or (main or {}).get("kind") or "epic"
        kinds[k] = kinds.get(k, 0) + 1
    return ", ".join(_plural(n, k) for k, n in kinds.items())


def kind_counts(items: list[Item]) -> str:
    """`2 gates, 1 question`: what a list of items is made of."""
    names: dict[str, int] = {}
    for i in items:
        if i.kind == "parked":
            k = "question" if i.extra.get("question") else "stopped epic"
        else:
            k = {"gate": "gate", "draft": "draft campaign", "control": "hold", "unclosed": "unclosed epic"}.get(i.kind, i.kind)
        names[k] = names.get(k, 0) + 1
    return ", ".join(_plural(n, k) for k, n in names.items())


def doing_line(root: Path, br: Callable[..., Any], initiatives: list[str] | None = None) -> str:
    """One line for 'Nothing needs you. The campaign is ...'."""
    beads = Beads(br)
    cur = current_campaigns(root, br, initiatives)
    if not cur:
        return "No campaign is running."
    camp, st = cur[0]
    if st.get("status") == "draft":
        return "The campaign is a draft."
    if not any(runner_alive(s) for _, s in cur):
        return ""                       # live_lines says it is not running
    views = describe._views(camp, st)
    lines = []
    for vs in describe._epics(views):
        w = describe._epic_words(vs, views, beads.lookup)
        if w and w != "done":
            lines.append(f"{describe._epic_label(vs, beads.lookup)}: {w}")
    more = f" (and {len(lines) - 1} more: {_epic_kinds(views, beads.lookup, lines)})" if len(lines) > 1 else ""
    head = lines[0] if lines else ("paused" if st.get("status") == "paused" else "waiting for earlier steps to finish")
    return f"The campaign is {head}{more}."


def render_item(it: Item, n: int | None = None, steps_only: bool = False) -> str:
    head = f"{n}. " if n else ""
    out = [] if steps_only else [f"{head}[{it.kind}] {it.title}"]
    out += [f"   {i}. {s}" for i, s in enumerate(it.steps, 1)]
    return "\n".join(out)


def render_todo(t: Todo, nothing: str = "Nothing needs you.") -> str:
    """The same three sections as /todo, as plain text (CLI)."""
    out: list[str] = []
    if t.needs:
        out.append("Needs you now\n\n" + "\n\n".join(render_item(it, n) for n, it in enumerate(t.needs, 1)))
    else:
        out.append(nothing)
    for head, group in (("Stopped in this campaign", [i for i in t.stopped if not i.extra.get("bug")]),
                        ("Stopped on a bug", [i for i in t.stopped if i.extra.get("bug")])):
        if group:
            out.append(f"{head}\n\n" + "\n\n".join(render_item(it, n) for n, it in enumerate(group, 1)))
    out += t.live
    if t.old:
        out.append(old_line(t, "`campaign parked`"))
    if t.other_gates:
        out.append(f"{t.other_gates} other open gate{'s' if t.other_gates != 1 else ''} not tied to this campaign.")
    return "\n\n".join(out)


def old_line(t: Todo, cmd: str = "/parked") -> str:
    n = len(t.old)
    return f"{n} epic{'s' if n != 1 else ''} stopped in earlier campaigns. {cmd} to review them"


def group_old(old: list[Item]) -> dict[str, list[Item]]:
    """Old stopped items grouped by reason (the reason line, ids stripped), biggest group first."""
    groups: dict[str, list[Item]] = {}
    for it in old:
        groups.setdefault(it.extra.get("meaning") or "stopped", []).append(it)
    return dict(sorted(groups.items(), key=lambda kv: -len(kv[1])))


def render_parked(old: list[Item]) -> str:
    if not old:
        return "Nothing is parked from earlier campaigns."
    out = []
    for meaning, its in group_old(old).items():
        out.append(f"{meaning[:1].upper()}{meaning[1:]} ({len(its)}):\n" + "\n".join(f"- {i.extra.get('label') or i.title}" for i in its))
    return "\n\n".join(out)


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
    return "\n".join(lines) + (f"\n(+{more} more, {kind_counts(items[k:])}: `campaign todo`)" if more > 0 else "")
