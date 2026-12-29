"""The verbs behind the page's buttons. All changes go through `ops/`, as the Telegram bot's do.

A press is checked against the state on disk at that moment, under the lock the bot also takes (`opgates.locked`),
so nothing applies to something that changed since it was shown. Nothing here merges, pushes, deletes a branch,
drafts a campaign or dispatches a new worker (an answered question re-dispatches the same one, as in the bot).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from campaign import config, guide, outcome, store
from channels import view
from channels.bridge import ACCEPT_DEFAULTS, NODE_RE, default_br, default_run
from ops import campaigns as opcamp, gates as opgates, parks as opparks
from ops import STALE, Outcome, act, dry_run

from . import ghview
from .model import DISPATCH_ID, TIMED_WAIT, WAIT_GRACE_S, clean, make_br

log = logging.getLogger(__name__)
AUDIT = Path(".heliograph") / "dashboard-actions.jsonl"
# minor choice: a longer text is refused rather than cut (one command line argument holds about 128k bytes)
MAX_TEXT = 10000
# minor choice: added to the comment that records a Revise on a blocked gate. A close reason stays `revise: <text>`,
# as the bot writes it; a comment beside it says the dashboard closed it.
VIA = " (via dashboard)"
# minor choice: a second Start within this long of one is refused; the campaign's state has not moved yet
START_GUARD_S = 60

# verb -> button text. "Resume (waiting worker)" in the brief is read as: the button says Resume.
LABELS = {"approve": "Approve", "revise": "Revise", "comment": "Comment", "check-merged": "Check merged",
          "campaign-approve": "Approve campaign", "start": "Start campaign", "pause": "Pause", "resume": "Resume",
          "stop": "Stop", "retry": "Retry", "drop": "Drop", "answer": "Answer", "accept-defaults": "Accept defaults",
          "resume-worker": "Resume"}
TEXT_LABELS = {"revise": "What should change?", "comment": "Your comment", "answer": "Your answer"}
# the bot's hash letter for each campaign and stopped-item verb ("x": the bot has no Stop button)
LETTERS = {"campaign-approve": "A", "start": "S", "pause": "p", "resume": "u", "stop": "x",
           "retry": "R", "drop": "D", "answer": "W", "accept-defaults": "K"}
GATE_VERBS = ("approve", "revise", "comment", "check-merged")
CAMPAIGN_VERBS = ("campaign-approve", "start", "pause", "resume", "stop")
PARK_VERBS = ("retry", "drop", "answer", "accept-defaults")
# verbs that settle an item: they appear under "Cleared today"
# Check merged only reports, so it never clears
CLEARING = ("approve", "revise", "campaign-approve", "start", "resume", "stop", "resume-worker", *PARK_VERBS)
# what the outcome and "Cleared today" say instead of the command that was run (dry run still lists the commands)
DONE = {"approve": "approved", "revise": "sent back for revision", "comment": "comment added",
        "campaign-approve": "campaign approved", "start": "campaign started", "pause": "campaign paused",
        "resume": "campaign resumed", "stop": "campaign stopped", "retry": "retry recorded", "drop": "drop recorded",
        "answer": "answer posted", "accept-defaults": "defaults accepted",
        "resume-worker": "the waiting mark was removed"}


TITLE_PRS = re.compile(r"\bPRs?\b\s*((?:#\d+(?:\s*(?:,|and|&|\+|/)\s*)?)+)", re.I)


@dataclass
class Result:
    verb: str
    ref: str
    out: Outcome
    next_step: str = ""
    cleared: bool = False

    @property
    def stale(self) -> bool:
        return self.out.message == STALE.message


def no(message: str) -> Outcome:
    return Outcome(False, message)


def campaign_verbs(root: Path, cid: str) -> list[str]:
    """The controls that apply to a campaign now."""
    cdir = root / cid
    if not NODE_RE.match(cid) or not (cdir / "campaign.yaml").is_file():
        return []
    if store.unreadable(cdir):
        return []
    camp, st = store.load_campaign(cdir), store.load_state(cdir)
    status, ctl = st.get("status"), store.control(cdir)
    if status in ("done", "rejected"):
        return []
    approved = store.is_approved(camp)
    out = []
    if not camp.get("approved"):     # only a draft: a changed approved campaign is not approved again from here
        out.append("campaign-approve")
    elif approved and not ctl and not guide.runner_alive(st):     # a run of changed items would exit at once
        out.append("start")
    if ctl:
        out.append("resume")
    elif approved or guide.runner_alive(st):     # whatever is running can be paused
        out.append("pause")
    if ctl != "stopped":
        out.append("stop")
    return out


def campaign_hash(root: Path, cid: str, verb: str) -> str | None:
    """The hash on a campaign button. Approving or starting also covers campaign.yaml itself: the bot's signature does
    not change when an item is added, and the owner must have seen what they approve.

    It also covers the control files themselves: the bot's only says paused or not, so a campaign that was resumed
    and paused again would still take the old Resume and lose the newer pause."""
    h = opcamp.item_hash(root, cid, LETTERS[verb])
    if not h:
        return None
    seen = b""
    for name in ("PAUSE", "STOP", "RESUMED"):     # RESUMED is left by `campaign resume`
        f = root / cid / name
        try:
            seen += f"|{name}|{f.stat().st_mtime_ns}|".encode() + f.read_bytes()
        except FileNotFoundError:
            continue
    if verb in ("campaign-approve", "start"):
        seen += (root / cid / "campaign.yaml").read_bytes()
    return hashlib.sha256(h.encode() + seen).hexdigest()[:8] if seen else h


def changed_since_approval(root: Path, cid: str) -> str | None:
    """Why an approved campaign offers no Start."""
    if store.unreadable(root / cid):
        return None
    camp = store.load_campaign(root / cid)
    if camp.get("approved") and not store.is_approved(camp):
        return ("The items changed since this campaign was approved, so it cannot run and Start is not offered. "
                "Undo the change to campaign.yaml, or draft a new campaign.")
    return None


def park_hash(root: Path, ref: str, verb: str) -> str | None:
    """The hash on a stopped item's button. The bot's does not change when the item runs again and stops with the
    same words, so this also covers when it stopped and what was said then."""
    h = opcamp.item_hash(root, ref, LETTERS[verb])
    if not h:
        return None
    rec = (guide.resolve_ref(root, ref) or ("", {}))[1]
    seen = json.dumps([h, rec.get("parked_at"), rec.get("summary"), rec.get("reason")], default=str)
    return hashlib.sha256(seen.encode()).hexdigest()[:8]


def finished_campaign(root: Path, ref: str) -> str | None:
    """The campaign of a stopped item when it is over, so that no runner reads a retry or an answer any more."""
    found = guide.resolve_ref(root, ref)
    if found and store.load_state(root / found[0]).get("status") in ("done", "rejected"):
        return found[0]
    return None


def stalled(root: Path, cid: str) -> str | None:
    """Why no runner acts on a new decision for this campaign, as a sentence; None when one does. The tick restarts
    neither a paused or stopped campaign nor one that halted for another reason than waiting for the owner."""
    held, st = store.control(root / cid), store.load_state(root / cid)
    halted = (st.get("status") == "halted" and not store.awaiting_human(st)
              and (st.get("halted") or {}).get("reason") != "stopped")
    if held:
        then = f", and then run `campaign run {cid}`" if halted else ""
        return f"It waits until the {held} campaign is resumed{then}."
    if halted:
        return f"Campaign {cid} has stopped and nothing restarts it by itself: run `campaign run {cid}`."
    return None


def gate_campaign(root: Path, g: dict) -> str | None:
    """The newest unfinished campaign that waits on this gate, recorded it, or holds its epic."""
    gid, epic = g["id"], str(g.get("parent") or guide._epic_of(g) or "")
    for cid in sorted(store.readable_ids(root) if root.is_dir() else [], key=guide._age, reverse=True):
        try:
            st = store.load_state(root / cid)
            if st.get("status") in ("done", "rejected"):
                continue
            if any(e.get("gate") == gid for e in st.get("awaited") or []) \
                    or any(f"gate:{gid}" in (r.get("artifacts") or []) for r in st["items"].values()):
                return cid
            for item in store.load_campaign(root / cid)["items"]:
                of = str(item.get("epic") or "")
                if of and (epic == of or epic.startswith(of + ".")):
                    return cid
        except Exception:  # noqa: BLE001 - one unreadable campaign must not hide the others
            continue
    return None


def park_verbs(root: Path, ref: str) -> list[str]:
    """As the bot offers them: a question can be answered, anything else retried; both can be dropped."""
    found = opparks.stopped(root, ref)
    if not found:
        return []
    _, task, kind = found
    if finished_campaign(root, ref):     # minor choice: only Drop, which still takes it off the list
        return ["drop"]
    return ["answer", "accept-defaults", "drop"] if kind == "question" and task else ["retry", "drop"]


def waiting_file(meta: Path, did: str) -> Path | None:
    """The mark of a worker that waits for the owner; a timed wait ends by itself and is not one."""
    if not DISPATCH_ID.fullmatch(did):
        return None
    for f in sorted((meta / ".claude" / "dispatch-logs").glob(f"{did}-*.waiting")):
        m = TIMED_WAIT.match(f.read_text(errors="replace"))
        if not m or datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").timestamp() + WAIT_GRACE_S <= time.time():
            return f
    return None


def waiting_hash(f: Path) -> str:
    return hashlib.sha256(f"{f.name}|{f.stat().st_mtime_ns}|{f.read_text(errors='replace')}".encode()).hexdigest()[:8]


def gate_prs(it: guide.Item, g: dict, hint: str | None = None) -> list[tuple[str, str]]:
    """Every PR known for a merge gate: the ones named on it and the one the campaign recorded. Empty when whether
    all of them are merged cannot be told."""
    texts = [g.get("description") or "", g.get("design") or ""]
    texts += [c.get("text") or "" for c in g.get("comments") or [] if isinstance(c, dict)]
    prs = opgates.covered_prs(g)
    if not prs and it.extra.get("pr"):
        prs = [(it.extra["pr_repo"], str(it.extra["pr"]))]
        # fewer known PRs than the gate covers: whether all are merged cannot be told
        named = {m for t in texts for m in opgates.PR_URL_RE.findall(t)} | set(prs)
        if len(named) < sum(str(lb).startswith("repo:") for lb in g.get("labels") or []):
            return []
        prs = sorted(named)
    recorded = opgates.PR_URL_RE.search(hint or "")
    if prs and recorded and recorded.groups() not in prs:
        prs = [*prs, recorded.groups()]
    # a PR the title names ("PR #9", "PRs #7 and #9") with no URL anywhere cannot be checked
    titled = {n for m in TITLE_PRS.findall(g.get("title") or "") for n in re.findall(r"\d+", m)}
    return prs if titled <= {str(n) for _, n in prs} else []


class Actions:
    def __init__(self, meta: Path, gh=None):
        self.meta = Path(meta)
        self.gh = gh or guide.default_gh               # asked at the press
        self.view_gh = gh or ghview.ViewGh()           # asked for the pages

    # -- reading -------------------------------------------------------------
    def br(self):
        """The real br; in dry run the private copy, because a read may make br rewrite its database."""
        return make_br(self.meta) if dry_run() else default_br(self.meta)

    def root(self) -> Path:
        return config.campaigns_root(self.meta, config.load(self.meta))

    def owner(self) -> str:
        try:
            import yaml
            for name in ("dashboard.yaml", "channels.yaml"):
                f = self.meta / ".heliograph" / name
                v = (yaml.safe_load(f.read_text()) or {}).get("owner") if f.exists() else None
                if v:
                    return str(v)
        except Exception:  # noqa: BLE001 - fall back to the campaign's assignee
            log.warning("cannot read the owner from the config", exc_info=True)
        return config.load(self.meta)["continuation"]["gate_assignee"]

    def in_scope(self, g: dict) -> bool:
        return guide.in_scope(g, guide.scope_initiatives(self.meta, config.load(self.meta)))

    def documents(self, g: dict) -> tuple[list, str]:
        """(the documents a gate's card shows, note when they cannot be read)."""
        docs, note = view.gate_docs(g, self.meta, lambda: opcamp.lab_root(self.root(), self.meta))
        # a feature's charter named on a gate the bot takes for a lab one
        if view.gate_kind(g) == "charter" and (found := view.feature_docs(g, self.meta)):
            return found, ""
        return docs, note

    def child_epics(self, g: dict, br) -> list[dict]:
        """The child epics a plan gate's card lists."""
        epic = g.get("parent") or guide._epic_of(g)
        if view.gate_kind(g) not in ("plan", "plan-to-design") or not epic:
            return []
        res = br("list", "--type", "epic", "--all", "--limit", "0")
        rows = (res.get("issues") if isinstance(res, dict) else res) or []
        return sorted((x for x in rows if str(x.get("id")).startswith(f"{epic}.")), key=lambda x: str(x["id"]))

    @staticmethod
    def shown_hash(g: dict, docs: list, note: str, kids: list) -> str:
        """The hash on a gate's button: the gate (the bot's hash) plus the documents and child epics on its card."""
        seen = json.dumps([opgates.gate_hash(g), [(d.name, d.text) for d in docs], note,
                           [(x.get("id"), x.get("title")) for x in kids]])
        return hashlib.sha256(seen.encode()).hexdigest()[:8]

    def pr_hint(self, gid: str) -> str | None:
        hint = None
        root = self.root()
        for cid in store.list_ids(root) if root.is_dir() else []:
            try:
                for rec in store.load_state(root / cid)["items"].values():
                    arts = rec.get("artifacts") or []
                    if f"gate:{gid}" in arts:
                        hint = next((a[3:] for a in arts if a.startswith("pr:")), hint)
            except Exception:  # noqa: BLE001 - one unreadable campaign must not hide the others
                continue
        return hint

    def gate_item(self, g: dict, br) -> guide.Item:
        it = guide.gate_item(g, self.meta, self.owner(), self.view_gh, self.pr_hint(g["id"]))
        return guide.gate_notes(it, g, br)

    # -- the audit log -------------------------------------------------------
    def history(self, every: bool = False) -> list[dict]:
        """Today's entries of the audit log, or all of them."""
        try:
            lines = (self.meta / AUDIT).read_text(errors="replace").splitlines()
        except OSError:
            return []
        today, out = datetime.now().date().isoformat(), []
        for line in lines:
            try:
                e = json.loads(line)
                if every or str(e["time"]).startswith(today):
                    out.append(e)
            except (ValueError, TypeError, KeyError):
                continue
        return out

    def done(self, ref: str, h: str, verbs: tuple, since: float | None = None) -> bool:
        """Whether this was pressed with success, at any time or since `since` (a timestamp)."""
        for e in self.history(every=True):
            if e.get("ok") and e.get("object") == ref and e.get("hash") == h and e.get("verb") in verbs:
                try:
                    if since is None or datetime.fromisoformat(e["time"]).timestamp() >= since:
                        return True
                except (ValueError, TypeError):
                    continue
        return False

    def acted(self, br, ref: str) -> str | None:
        """What was already done to a stopped item (in Telegram, by hand or here) and is not yet picked up."""
        actor = config.load(self.meta).get("actor", "campaign")
        return opparks.acted(br, self.root(), ref, self.owner(), actor)

    def loggable(self) -> bool:
        """Whether a line can be added to the audit log. Creates nothing."""
        f = self.meta / AUDIT
        try:
            if f.exists():
                os.close(os.open(f, os.O_RDWR | os.O_APPEND))
                return True
            d = next(p for p in f.parents if p.exists())
            return d.is_dir() and os.access(d, os.W_OK | os.X_OK)
        except OSError:
            return False

    def record(self, res: Result, h: str) -> None:
        f = self.meta / AUDIT
        f.parent.mkdir(parents=True, exist_ok=True)
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "verb": res.verb, "object": res.ref, "hash": h,
                 "ok": res.out.ok, "cleared": res.cleared, "outcome": res.out.message[:500]}
        fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(entry) + "\n").encode())     # one write: lines do not tear
        finally:
            os.close(fd)

    # -- pressing ------------------------------------------------------------
    def press(self, verb: str, ref: str, h: str, text: str) -> Result:
        text = clean(text).replace("\x00", "").replace("\r\n", "\n").strip()
        ref, h = clean(ref)[:200], clean(h)[:64]
        res = Result(verb, ref, no("unknown action, nothing was recorded"))
        with opgates.locked(self.meta):
            try:
                if not NODE_RE.match(ref):
                    res.out = STALE
                elif verb in TEXT_LABELS and not text:
                    res.out = no("nothing recorded: the text was empty")
                elif len(text) > MAX_TEXT:
                    res.out = no(f"nothing recorded: the text is longer than {MAX_TEXT} characters")
                elif not dry_run() and not self.loggable():
                    res.out = no(f"nothing was done: the action log ({AUDIT}) cannot be written")
                elif verb in GATE_VERBS:
                    self._gate(res, h, text)
                elif verb in CAMPAIGN_VERBS:
                    self._campaign(res, h)
                elif verb in PARK_VERBS:
                    self._park(res, h, text)
                elif verb == "resume-worker":
                    self._worker(res, h)
            except subprocess.TimeoutExpired:
                res.out = no("failed: a command took too long; check the item before pressing again")
            except (Exception, SystemExit) as e:  # noqa: BLE001 - the page must always answer
                log.exception("action %s %s failed", verb, ref)
                res.out = no(f"failed: {str(e)[:300]}")
            res.cleared = res.cleared and res.out.ok
            if res.out.ok and not dry_run() and res.verb in DONE:
                said = "revision recorded as a comment" if res.out.state == "blocked" else DONE[res.verb]
                res.out = replace(res.out, message=said)
            if isinstance(self.view_gh, ghview.ViewGh):
                self.view_gh.forget()
            if dry_run():
                if res.out.would:      # nothing was done, so do not say what happens next
                    res.next_step = ""
            else:
                try:
                    self.record(res, h)
                except OSError:
                    log.exception("cannot write the audit log")
                    res.out = Outcome(res.out.ok, f"{res.out.message} (NOT logged: {AUDIT} could not be written)",
                                      res.out.next_verbs, res.out.would)
        return res

    def _wake(self, would: list, root: Path, gid: str | None = None, ref: str | None = None) -> None:
        opcamp.wake(root, lambda cid: would.extend(opcamp.launch(self.meta, root / cid, cid).would), gid, ref)

    def _with(self, out: Outcome, would: list) -> Outcome:
        return Outcome(out.ok, out.message, out.next_verbs, tuple(out.would) + tuple(would))

    def _gate(self, res: Result, h: str, text: str) -> None:
        br, gid, verb = self.br(), res.ref, res.verb
        try:
            g = opgates.current(br, gid)
        except RuntimeError as e:     # no such issue (any more)
            log.warning("cannot show %s: %s", gid, str(e).split("\n")[0])
            g = None
        is_gate = bool(g) and g.get("issue_type") == "gate"
        if not is_gate or not self.in_scope(g) or g.get("status") != "open" \
                or self.shown_hash(g, *self.documents(g), self.child_epics(g, br)) != h:
            res.out = STALE
            return
        h = opgates.gate_hash(g)     # ops/ compares the gate alone
        if verb == "comment":
            res.out = opgates.comment(br, gid, "dashboard", f"[via dashboard] {text}")
            res.next_step = "The comment is on the gate, which is still waiting for your decision."
            return
        root = self.root()
        would: list = []
        if verb == "revise":
            res.out = opgates.revise(br, gid, h, text, owner=self.owner(), note=VIA)
            if res.out.message == STALE.message:
                return
            blocked = res.out.state == "blocked"
            res.next_step = ("The revision is recorded as a comment; the blocked gate stays open." if blocked else
                             "Sent back for revision. The campaign picks it up.")
            res.cleared = not blocked
            if res.out.ok and not blocked:
                try:
                    said = opgates.comment(br, gid, "dashboard", "[via dashboard] closed with Revise")
                    would.extend(said.would)
                except RuntimeError:
                    log.warning("cannot comment on %s", gid, exc_info=True)
            self._wake(would, root, gid=gid)
            if not blocked and (why := self._gate_stalled(root, g)):
                res.next_step = f"Sent back for revision. {why}"
            res.out = self._with(res.out, would)
            return
        it = self.gate_item(g, br)
        ex, prs = it.extra, []
        if ex.get("blocked") and verb == "approve":
            res.out = no(outcome.blocked_words(ex["blocked"]))
            return
        if guide.gate_kind(g) == "build":
            prs = gate_prs(it, g, self.pr_hint(gid))
            if not prs:
                res.out = no("not approved: no PR, or not every PR, is recorded on this gate, so the merge cannot be checked")
                return
            if verb == "check-merged":
                self._check_merged(res, prs, ex)
                return
        elif verb == "check-merged":
            res.out = no("this gate has no pull request to check")
            return
        out = opgates.approve(br, gid, h, "dashboard", self.gh, prs=prs)
        if not out.ok:
            res.out = out if out.message == STALE.message else no(f"not approved: {out.message}")
            return
        self._wake(would, root, gid=gid)
        res.out = self._with(out, would)
        why = self._gate_stalled(root, g)
        if ex.get("pr"):
            res.next_step = f"Approved. Next: git -C {ex['local_repo']} pull --ff-only" + (f"\n{why}" if why else "")
        else:
            res.next_step = f"Approved. {why or 'The campaign carries on.'}"
        res.cleared = True

    @staticmethod
    def _gate_stalled(root: Path, g: dict) -> str | None:
        cid = gate_campaign(root, g)
        return stalled(root, cid) if cid else None

    def _check_merged(self, res: Result, prs: list, ex: dict) -> None:
        """Only reports: closing the gate is left to Approve, which asks GitHub again."""
        refusal, _ = opgates.unmerged(self.gh, prs)
        if refusal:
            res.out = no(refusal.message)
            return
        said = ", ".join(f"PR #{n} is merged" for _, n in prs)
        res.out = Outcome(True, f"{'dry run, nothing changed; ' if dry_run() else ''}{said}; nothing was closed")
        res.next_step = "The gate is still blocked." if ex.get("blocked") else "Press Approve to close the gate."

    def _campaign(self, res: Result, h: str) -> None:
        root, cid, verb = self.root(), res.ref, res.verb
        if (verb not in campaign_verbs(root, cid) or campaign_hash(root, cid, verb) != h
                or (verb == "start" and self.done(cid, h, ("start",), time.time() - START_GUARD_S))):
            res.out = STALE
            return
        run, cdir = default_run(self.meta), root / cid
        if verb == "campaign-approve":
            res.out = opcamp.approve(run, cid, self.owner())
            res.next_step, res.cleared = "Approved. Next: start it.", True
        elif verb == "start":
            res.out = opcamp.launch(self.meta, cdir, cid)
            res.next_step, res.cleared = f"Started in the background (log: campaigns/{cid}/run.log).", True
        elif verb == "pause":
            res.out = opcamp.pause(cdir, "paused via dashboard\n")
            res.next_step = "It stops between steps. Press Resume when ready."
        elif verb == "resume":
            res.out = opcamp.resume(run, cid)
            res.cleared = True
            res.next_step = ("The next tick continues it, or start it now." if "start" in campaign_verbs(root, cid)
                             else stalled(root, cid) or "It carries on.")
        else:
            res.out = opcamp.stop(run, cid)
            res.next_step, res.cleared = "Stopped. Resume undoes this.", True

    def _park(self, res: Result, h: str, text: str) -> None:
        root, ref, verb = self.root(), res.ref, res.verb
        if verb not in park_verbs(root, ref) or park_hash(root, ref, verb) != h:
            res.out = STALE
            return
        br, would = self.br(), []
        # the record only moves when the runner reads the answer: do not answer it twice meanwhile. The issues say
        # so for both front ends; the log also covers an answer the driver's rule does not read ("campaign ...")
        stopped_at = opparks.when(((guide.resolve_ref(root, ref) or ("", {}))[1]).get("parked_at"))
        since = stopped_at - 1 if stopped_at else None
        if self.acted(br, ref) or any(self.done(ref, park_hash(root, ref, v), (v,), since)
                                      for v in PARK_VERBS):
            res.out = STALE
            return
        epic, task, _ = opparks.stopped(root, ref)
        res.cleared = True
        cid = (guide.resolve_ref(root, ref) or ("", {}))[0]
        if verb in ("retry", "drop"):
            mark = opparks.retry if verb == "retry" else opparks.drop
            out = mark(br, epic, self.owner())
            self._wake(would, root, ref=ref)
            res.out = self._with(out, would)
            then = ("It leaves the list." if finished_campaign(root, ref) else
                    stalled(root, cid) or "The campaign picks it up within a minute.")
            res.next_step = f"{verb} recorded. {then}"
            return
        if verb == "accept-defaults":
            text = ACCEPT_DEFAULTS
        if text.startswith("campaign "):     # the runner takes these for its own notes and never reads them
            res.out, res.cleared = no("nothing recorded: the campaign ignores an answer beginning 'campaign '; "
                                      "word it differently"), False
            return
        out = opparks.answer(br, self._dispatch, task, self.owner(), text, lambda: self._wake(would, root, ref=ref))
        lead = (f"Answer posted, but starting the worker again failed: {out.state}." if out.state else
                "Answer posted and the worker started again.")
        then = stalled(root, cid) or f"The campaign {'still ' if out.state else ''}resumes this item."
        res.next_step = f"{lead} {then}"
        res.out = self._with(out, would)

    def _dispatch(self, argv: list) -> str:
        """Run dispatch.sh (`argv` starts with bash)."""
        env = {**os.environ, "HELIOGRAPH_META_REPO": str(self.meta)}
        p = subprocess.run(argv, cwd=self.meta, env=env, capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip()[-200:] or f"exit {p.returncode}")
        return p.stdout

    def _worker(self, res: Result, h: str) -> None:
        f = waiting_file(self.meta, res.ref)
        if f is None or waiting_hash(f) != h:
            res.out = STALE
            return
        res.out = act(f"delete {f}", f.unlink)
        res.next_step, res.cleared = "The worker resumes within half a minute.", True
