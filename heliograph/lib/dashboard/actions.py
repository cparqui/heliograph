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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from campaign import config, guide, outcome, store
from channels.bridge import ACCEPT_DEFAULTS, NODE_RE, default_br, default_run
from ops import campaigns as opcamp, gates as opgates, parks as opparks
from ops import STALE, Outcome, act, dry_run

from .model import DISPATCH_ID, TIMED_WAIT, WAIT_GRACE_S, clean, make_br

log = logging.getLogger(__name__)
AUDIT = Path(".heliograph") / "dashboard-actions.jsonl"
# minor choice: a longer text is refused rather than cut (one command line argument holds about 128k bytes)
MAX_TEXT = 10000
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
CLEARING = ("approve", "revise", "campaign-approve", "resume-worker", *PARK_VERBS)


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
    not change when an item is added, and the owner must have seen what they approve."""
    h = opcamp.item_hash(root, cid, LETTERS[verb])
    if h and verb in ("campaign-approve", "start"):
        h = hashlib.sha256(h.encode() + (root / cid / "campaign.yaml").read_bytes()).hexdigest()[:8]
    return h


def changed_since_approval(root: Path, cid: str) -> str | None:
    """Why an approved campaign offers no Start."""
    if store.unreadable(root / cid):
        return None
    camp = store.load_campaign(root / cid)
    if camp.get("approved") and not store.is_approved(camp):
        return ("The items changed since this campaign was approved, so it cannot run and Start is not offered. "
                "Undo the change to campaign.yaml, or draft a new campaign.")
    return None


def park_verbs(root: Path, ref: str) -> list[str]:
    """As the bot offers them: a question can be answered, anything else retried; both can be dropped."""
    found = opparks.stopped(root, ref)
    if not found:
        return []
    _, task, kind = found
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
        self.gh = gh or guide.default_gh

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
        it = guide.gate_item(g, self.meta, self.owner(), self.gh, self.pr_hint(g["id"]))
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
        if not is_gate or not self.in_scope(g) or opgates.is_stale(g, h):
            res.out = STALE
            return
        if verb == "comment":
            res.out = opgates.comment(br, gid, "dashboard", f"[via dashboard] {text}")
            res.next_step = "The comment is on the gate, which is still waiting for your decision."
            return
        root = self.root()
        would: list = []
        if verb == "revise":
            # the close reason is the bot's `revise: <text>`; the audit log says it came from here
            reason = f"revise: {text}"
            res.next_step = "Sent back for revision. The campaign picks it up."
            res.cleared = True
            if outcome.open_blockers(br, g):     # a blocked gate cannot be closed: a revise: comment is read too
                res.out = opgates.comment(br, gid, self.owner(), f"{reason} (via dashboard)")
                res.next_step = "The revision is recorded as a comment; the blocked gate stays open."
                res.cleared = False
            else:
                res.out = opgates.close(br, gid, reason)
            self._wake(would, root, gid=gid)
            res.out = self._with(res.out, would)
            return
        it = self.gate_item(g, br)
        # Check merged only asks GitHub and closes nothing (the bot's button also approves; this page has Approve)
        if it.extra.get("blocked") and verb == "approve":
            res.out = no(outcome.blocked_words(it.extra["blocked"]))
            return
        reason, ex = "approved: via dashboard", it.extra
        if guide.gate_kind(g) == "build":
            prs = gate_prs(it, g, self.pr_hint(gid))
            if not prs:
                res.out = no("not approved: no PR, or not every PR, is recorded on this gate, so the merge cannot be checked")
                return
            for repo, n in prs:
                merged = opgates.check_merged(self._gh_out, n, repo)
                if not merged.ok:
                    info = guide.pr_info(self.gh, repo, n) or {}
                    res.out = no(("not approved: " if verb == "approve" else "") + str(opgates.merge_refusal(n, repo, info.get("state"), info.get("mergeable"))
                                                        or merged.message))
                    return
            if verb == "check-merged":
                said = ", ".join(f"PR #{n} is merged" for _, n in prs)
                res.out = Outcome(True, f"dry run, nothing changed; {said}" if dry_run() else f"{said}; nothing was closed")
                res.next_step = ("The gate is still blocked." if it.extra.get("blocked") else
                                 "Press Approve to close the gate.")
                return
            if opgates.is_stale(opgates.current(br, gid), h):     # changed while we asked GitHub
                res.out = STALE
                return
        elif verb == "check-merged":
            res.out = no("this gate has no pull request to check")
            return
        res.out = opgates.close(br, gid, reason)
        self._wake(would, root, gid=gid)
        res.out = self._with(res.out, would)
        res.next_step = (f"Approved. Next: git -C {ex['local_repo']} pull --ff-only" if ex.get("pr") else
                         "Approved. The campaign carries on.")
        res.cleared = True

    def _gh_out(self, args: list) -> str:
        return self.gh(args) or ""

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
            res.next_step = f"Started in the background (log: campaigns/{cid}/run.log)."
        elif verb == "pause":
            res.out = opcamp.pause(cdir, "paused via dashboard\n")
            res.next_step = "It stops between steps. Press Resume when ready."
        elif verb == "resume":
            res.out = opcamp.resume(run, cid)
            res.next_step = "The next tick continues it, or start it now."
        else:
            res.out = opcamp.stop(run, cid)
            res.next_step = "Stopped. Resume undoes this."

    def _park(self, res: Result, h: str, text: str) -> None:
        root, ref, verb = self.root(), res.ref, res.verb
        if verb not in park_verbs(root, ref) or opcamp.item_hash(root, ref, LETTERS[verb]) != h:
            res.out = STALE
            return
        br, would = self.br(), []
        # the record only moves when the runner reads the answer: do not answer it twice meanwhile. The issues say
        # so for both front ends; the log also covers an answer the driver's rule does not read ("campaign ...")
        stopped_at = opparks.when(((guide.resolve_ref(root, ref) or ("", {}))[1]).get("parked_at"))
        since = stopped_at - 1 if stopped_at else None
        if self.acted(br, ref) or any(self.done(ref, opcamp.item_hash(root, ref, LETTERS[v]), (v,), since)
                                      for v in PARK_VERBS):
            res.out = STALE
            return
        epic, task, _ = opparks.stopped(root, ref)
        res.cleared = True
        if verb in ("retry", "drop"):
            mark = opparks.retry if verb == "retry" else opparks.drop
            out = mark(br, epic, self.owner())
            self._wake(would, root, ref=ref)
            res.out = self._with(out, would)
            res.next_step = f"{verb} recorded. The campaign picks it up within a minute."
            return
        if verb == "accept-defaults":
            text = ACCEPT_DEFAULTS
        posted = opgates.comment(br, task, self.owner(), text)
        self._wake(would, root, ref=ref)
        try:
            again = opparks.redispatch(self._dispatch, task)
            would += again.would
            res.next_step = "Answer posted and the worker started again. The campaign resumes this item."
        except Exception as e:  # noqa: BLE001 - the answer is recorded
            res.next_step = f"Answer posted, but starting the worker again failed: {str(e)[:200]}. The campaign still resumes this item."
        res.out = self._with(posted, would)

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
