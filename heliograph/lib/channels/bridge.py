"""Gate bridge: br gates <-> channel buttons. Approve/Revise close gates; free text becomes br comments."""
from __future__ import annotations

import hashlib
import json as _json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from campaign import outcome
from campaign import guide, store as cstore
from campaign import config as cconfig
from ops import STALE, campaigns as opcamp, gates as opgates, parks as opparks
from . import describe, view
from .base import Action, Channel, Reply, clip

log = logging.getLogger("channels.bridge")
MAX_CB = 64
ACCEPT_DEFAULTS = "OWNER ANSWER: accept the proposed defaults as listed"
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._#-]*$")   # campaign node ids carry a stage: <epic>#charter
PAGE = 8
HELP = ("/todo - what needs you in the current campaign, with steps and buttons\n"
        "/parked - epics stopped in earlier campaigns that are still open\n"
        "/gates - list open gates assigned to you (with buttons)\n"
        "/view <gate-id> - read what a gate is asking you to approve\n"
        "/status - campaign status\n"
        "/pause <campaign-id> - pause a campaign\n"
        "/help - this text\n"
        "Reply to a gate message with text to comment on it.")


class BrError(RuntimeError):
    pass


def default_br(project: Path) -> Callable[..., Any]:
    """Same wrapper style as campaign.handlers.build.default_br."""
    def br(*args: str, json: bool = True) -> Any:  # noqa: A002
        cmd = ["br", *map(str, args)] + (["--json"] if json else [])
        p = subprocess.run(cmd, cwd=project, capture_output=True, text=True, env={**os.environ, "RUST_LOG": "error"})
        if p.returncode != 0:
            raise BrError(f"br {args[0]} failed ({p.returncode}): {p.stderr.strip()[:300]}")
        if not json:
            return p.stdout
        return _json.loads(p.stdout) if p.stdout.strip() else None
    return br


def default_run(project: Path) -> Callable[[list[str]], str]:
    def run(argv: list[str]) -> str:
        env = {**os.environ, "HELIOGRAPH_META_REPO": str(project),
               "PYTHONPATH": str(Path(__file__).resolve().parents[1]) + os.pathsep + os.environ.get("PYTHONPATH", "")}
        p = subprocess.run([sys.executable, "-m", *argv], cwd=project, capture_output=True, text=True, env=env, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(describe.short_reason(p.stderr) or f"exit {p.returncode}")
        return p.stdout
    return run


gate_hash = opgates.gate_hash


gate_initiatives = guide.gate_initiatives
in_scope = guide.in_scope


def _issues(res: Any) -> list[dict]:
    if isinstance(res, dict):
        res = res.get("issues", [])
    return list(res or [])


class Bridge:
    def __init__(self, channel: Channel, br: Callable[..., Any], owner: str, state_path: str | Path,
                 campaigns_dir: str | Path | None = None, run: Callable[[list[str]], str] | None = None,
                 actor: str = "channels", gh: Callable[[list[str]], str | None] | None = None,
                 meta: str | Path | None = None, lab_root: str | Path | None = None,
                 git: view.GitFn | None = None, launch: Callable[[str], None] | None = None,
                 retry_parked: Callable[[], bool] | None = None, now: Callable[[], float] = time.time,
                 *, initiatives: list[str] | tuple[str, ...]):
        if not initiatives:
            raise ValueError("initiatives must be non-empty (use ['*'] for everything)")
        self.initiatives = tuple(initiatives)
        self.ch, self.br, self.owner, self.actor = channel, br, owner, actor
        self.now = now
        self.gh = gh or guide.default_gh
        self.git = git or view.default_git
        self._lab_root_arg = Path(lab_root) if lab_root else None
        self.meta = Path(meta) if meta else (Path(campaigns_dir).parent if campaigns_dir else Path("."))
        self._launch = launch or self._default_launch
        self._retry_parked = retry_parked or self._cfg_retry_parked
        self.state_path = Path(state_path)
        self.campaigns_dir = Path(campaigns_dir) if campaigns_dir else None
        self.run = run
        self.state = self._load()
        self.prune_state()

    def prune_state(self) -> None:
        """Drop remembered gates/refs/prompts that point at gates outside the scope (stale refs cannot act on them)."""
        gone = set()
        for gid in list(self.state["gates"]):
            g = self._get(gid, scoped=False)
            if g is None or not in_scope(g, self.initiatives):
                gone.add(gid)
        if not gone:
            return
        for gid in gone:
            self.state["gates"].pop(gid, None)
        for k in ("refs",):
            self.state[k] = {r: t for r, t in self.state[k].items() if t not in gone}
        self.state["prompts"] = {r: p for r, p in self.state["prompts"].items() if p.get("gate") not in gone}
        self._save()

    # -- state --------------------------------------------------------------
    def _load(self) -> dict:
        try:
            s = _json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            s = {}
        for k in ("gates", "refs", "prompts"):
            s.setdefault(k, {})
        return s

    def _save(self) -> None:
        for k in ("refs", "prompts"):   # bound growth
            d = self.state[k]
            for old in list(d)[:-500]:
                del d[old]
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(_json.dumps(self.state, indent=1))
        os.replace(tmp, self.state_path)

    # -- gates --------------------------------------------------------------
    def open_gates(self) -> list[dict]:
        out = []
        for g in _issues(self.br("list", "--type", "gate", "--status", "open", "--assignee", self.owner)):
            if "labels" not in g:    # list output without labels: fall back to show
                g = self._get(g["id"], scoped=False) or g
            if in_scope(g, self.initiatives):
                out.append(g)
        return out

    def _get(self, gid: str, scoped: bool = True) -> dict | None:
        """Fetch a gate; with scoped=True (default) a gate outside the initiative set reads as missing."""
        try:
            res = self.br("show", gid)
        except BrError:
            return None
        res = res[0] if isinstance(res, list) and res else res
        if not isinstance(res, dict):
            return None
        return res if (not scoped or in_scope(res, self.initiatives)) else None

    def _cb(self, gid: str, verb: str, h: str) -> str:
        return f"g:{gid}:{verb}:{h}"

    def _lab_root(self) -> Path:
        """Lab repo: explicit arg, else `lab_root` in a campaign budget (newest first), else $HELIOGRAPH_LAB_ROOT / sibling."""
        return self._lab_root_arg or opcamp.lab_root(self._root(), self.meta)

    def _gate_item(self, g: dict) -> guide.Item:
        it = guide.gate_notes(guide.gate_item(g, self.meta, self.owner, self.gh), g, self.br)
        it.title = guide.gate_title(g, guide._epic_of(g), guide.Beads(self.br))
        return it

    def _gate_ui(self, g: dict, it: guide.Item, h: str, merged_now: bool = False) -> tuple[str, list[Action]]:
        """Message text + buttons for a gate: Approve only once its PR is merged (or when that cannot be checked)."""
        gid, ex = g["id"], it.extra
        kind = view.gate_kind(g)
        lines = [view.HOW_TO_ANSWER[kind]]
        if kind == "build":     # the merge steps; the br commands are replaced by the buttons
            lines = [s for s in it.steps if "br close" not in s and "br comments" not in s
                     and not s.startswith("Read what it delivers")] + lines
        else:
            lines += [s for s in it.steps if s == ex.get("note") or s.startswith("Unblocks:")]
        lines.append("Tap View to read it before you approve.")
        text = f"{it.title}\n\n" + self._delivers(it) + "\n".join(f"- {s}" for s in lines)
        text = self._plain(text, gid)
        acts: list[Action] = []
        approve = Action(self._cb(gid, "a", h), "Approve")
        if ex.get("blocked"):
            text += "\n\n" + self._plain(outcome.blocked_words(ex["blocked"]), gid)
            if ex.get("pr"):
                acts.append(Action("", f"Open PR #{ex['pr']}", url=ex["pr_url"]))
        elif ex.get("pr"):
            acts.append(Action("", f"Open PR #{ex['pr']}", url=ex["pr_url"]))
            if ex.get("pr_state") is None:
                text += "\n\nWarning: could not check the PR state (gh unavailable); Approve is allowed, make sure it is merged."
                acts.append(approve)
            elif ex["pr_state"] == "MERGED" or merged_now:
                acts.append(approve)
            else:
                acts.append(Action(self._cb(gid, "c", h), "Check merged"))
        else:
            acts.append(approve)
        acts.append(Action(self._cb(gid, "r", h), "Revise"))
        acts.append(Action(self._cb(gid, "view", h), "View"))
        return text, acts

    @staticmethod
    def _delivers(it: guide.Item) -> str:
        d = it.extra.get("delivers")
        if not d and it.steps and it.steps[0].startswith("Read what it delivers: "):
            d = it.steps[0].split(": ", 1)[1]
        return f"It delivers: {d}\n\n" if d else ""

    def _send_gate(self, g: dict) -> None:
        h = gate_hash(g)
        it = self._gate_item(g)
        text, acts = self._gate_ui(g, it, h)
        if any(len(a.id.encode()) > MAX_CB for a in acts):
            log.warning("gate id %s too long for button data; sending without buttons", g["id"])
            ref = self.ch.send(text + f"\n\n(too long for buttons; run: br close {g['id']}{' --force' if outcome.deferred_blockers(self.br, g) else ''} --reason \"approved: ...\")")
        else:
            ref = self.ch.send(text, acts)
        self.state["gates"][g["id"]] = h
        blocked = set(self.state.get("blocked", [])) - {g["id"]}
        self.state["blocked"] = sorted(blocked | ({g["id"]} if it.extra.get("blocked") else set()))
        self.state["refs"][ref] = g["id"]

    def approve_merged(self) -> None:
        """Approve merge gates whose PRs the owner has merged, tell them, and restart a runner waiting on one."""
        closed: list = []
        for g, reason in guide.approve_merged_gates(self.br, self.gh, list(self.initiatives), self.meta, closed):
            title = guide.gate_title(g, guide._epic_of(g), guide.Beads(self.br))
            self.state["gates"].pop(g["id"], None)
            self._wake(g["id"])
            self.ch.send(f"Approved: {title}. {reason.replace('approved: merged', 'Merged', 1)}")
        for g, _epic in closed:      # the gate may have been approved earlier: the runner can go on now
            self._wake(g["id"])

    def push_gates(self, force: bool = False) -> int:
        self.approve_merged()
        gates = self.open_gates()
        sent = 0
        for g in gates:
            freed = (g["id"] in self.state.get("blocked", [])      # its Approve button was withheld: send again once possible
                     and not outcome.approval_blockers(self.br, self._get(g["id"], scoped=False) or g))
            if force or freed or self.state["gates"].get(g["id"]) != gate_hash(g):
                self._send_gate(g)
                sent += 1
        live = {g["id"] for g in gates}
        for gid in [k for k in self.state["gates"] if k not in live]:
            self._closed_elsewhere(gid)
            del self.state["gates"][gid]
        self._save()
        return sent

    def _closed_elsewhere(self, gid: str) -> None:
        """Rewrite a gate's old messages, dropping their buttons, when something else closed it (design change 3).

        The bot forgets the gates it closes itself, so what is left here was closed by someone else.
        """
        g = self._get(gid, scoped=False)
        if not g or g.get("status") != "closed":
            return
        reason = str(g.get("close_reason") or "")
        # a `merged PR` close reason is the same from every front end: the dashboard says so in a comment
        web = "via dashboard" in reason or any(
            isinstance(c, dict) and c.get("author") == "dashboard" and str(c.get("text")).startswith("[via dashboard] closed")
            for c in g.get("comments") or [])
        where = "via dashboard" if web else "elsewhere"
        word = "approved" if reason.startswith("approved") else "sent back for revision" if reason.startswith("revise:") else "closed"
        title = guide.gate_title(g, guide._epic_of(g), guide.Beads(self.br))
        for ref in [k for k, v in self.state["refs"].items() if v == gid]:
            try:
                self.ch.edit(ref, f"{title}: closed {where}: {word}")
            except Exception:  # noqa: BLE001 - an old message that cannot be edited must not stop the push
                log.warning("could not edit the message for gate %s", gid)

    # -- replies ------------------------------------------------------------
    def handle(self, r: Reply) -> None:
        try:
            if r.kind == "action":
                self._action(r)
            else:
                self._text(r)
        except BrError as e:
            self.ch.send(f"br error: {e}", ref=r.ref)
        except Exception as e:  # noqa: BLE001 - one bad reply must not kill the serve loop
            log.exception("handling reply failed")
            self.ch.send(f"error: {type(e).__name__}", ref=r.ref)
        self._save()

    def _stale(self, r: Reply) -> None:
        self.ch.ack(r, "gate changed")
        self.ch.send("This gate changed, see the new message. Nothing was recorded.", ref=r.ref)

    def _rejected(self, r: Reply) -> None:
        self.ch.ack(r, "nothing recorded")
        self.ch.send("Nothing was recorded: this item changed or is no longer waiting since that message was sent. "
                     "Send /todo for the current list.", ref=r.ref)

    def _action(self, r: Reply) -> None:
        if t := re.fullmatch(r"t:([ip]):([0-9a-f]+)", r.payload):
            return self._menu_action(r, *t.groups())
        m = re.fullmatch(r"g:(.+):([A-Za-z]+):([0-9a-f]{8})", r.payload)
        if not m:
            self.ch.ack(r, "unknown action, nothing recorded")
            return
        gid, verb, h = m.groups()
        if verb == "view":
            return self._view_action(r, gid, h)
        if verb in ("a", "r", "c"):
            return self._gate_action(r, gid, verb, h)
        return self._item_action(r, gid, verb, h)

    def _view_action(self, r: Reply, gid: str, h: str) -> None:
        g = self._get(gid, scoped=False)
        if g and not in_scope(g, self.initiatives):
            self.ch.ack(r, "not a campaign gate")
            self.ch.send("not a campaign gate", ref=r.ref)
            return
        if opgates.is_stale(g, h):
            return self._stale(r)
        self.ch.ack(r, "sending")
        self._send_view(g, r.ref)

    def _plain(self, text: str, gid: str = "") -> str:
        def name(iid: str) -> str | None:
            return self._epic_name(iid) if self._lookup(iid) else None
        return view.plain_ids(text, name, gid)

    def _send_view(self, g: dict, ref: str | None) -> None:
        kind = view.gate_kind(g)
        docs, note = view.gate_docs(g, self.meta, self._lab_root, self.git)
        title = guide.gate_title(g, guide._epic_of(g), guide.Beads(self.br))
        parts = [title]
        if kind == "build":
            ex = self._gate_item(g).extra
            if ex.get("pr"):
                t = ""
                try:
                    t = str((_json.loads(self.gh(["pr", "view", str(ex["pr"]), "--json", "title", "-R", ex["pr_repo"]]) or "{}") or {}).get("title") or "")
                except (ValueError, AttributeError):
                    pass
                parts.append(f"PR #{ex['pr']}" + (f": {t}" if t else "") + f"\n{ex['pr_url']}")
            else:
                note = "No pull request is recorded on this approval yet."
        parts.append(self._plain(view.decision_text(g), g["id"]))
        if note:
            parts.append(self._plain(note, g["id"]))
        parts.append("How to answer: " + view.HOW_TO_ANSWER[kind])
        view.deliver(self.ch, [*docs, view.Doc("decision.txt", "\n\n".join(parts))], ref)

    def _gate_action(self, r: Reply, gid: str, verb: str, h: str) -> None:
        g = self._get(gid, scoped=False)
        if g and not in_scope(g, self.initiatives):
            self.ch.ack(r, "not a campaign gate")
            self.ch.send("not a campaign gate", ref=r.ref)
            return
        if opgates.is_stale(g, h):
            return self._stale(r)
        it = self._gate_item(g)
        ex = it.extra
        if verb == "r":
            self.ch.ack(r, "send your revision")
            ref = self.ch.send(f"Revise \"{it.title}\": reply to this message with what should change.", ref=r.ref, force_reply=True)
            self.state["prompts"][ref] = {"gate": gid, "hash": h}
            return
        if ex.get("blocked"):
            return self._refused(r, g, it, h)
        # which PRs must be merged is ops/' choice, the same as the dashboard's
        prs = opgates.gate_prs(g, opgates.recorded_pr(self._root(), gid))[0] if ex.get("pr") else []

        def not_merged(refusal) -> None:
            n = refusal.pr or ex["pr"]
            self.ch.ack(r, f"merge PR #{n} first" if refusal.state == "OPEN" else "not mergeable")
            self.ch.send("Not approved: " + refusal.message + ".", ref=r.ref)
            text, acts = self._gate_ui(g, it, h)
            self.ch.edit(r.ref, text, acts)

        if verb == "c":
            refusal, _ = opgates.unmerged(self.gh, prs, strict=False)
            if refusal:
                return not_merged(refusal)
            self.approve_merged()
            if (self._get(gid, scoped=False) or {}).get("status") == "closed":
                self.ch.ack(r, "approved")
                self.ch.edit(r.ref, f"Approved: {it.title}. Next: git -C {ex['local_repo']} pull --ff-only")
                return
            self.ch.ack(r, "merged")
            text, acts = self._gate_ui(g, it, h, merged_now=True)
            self.ch.edit(r.ref, text + f"\n\nPR #{ex['pr']} is merged. Next: git -C {ex['local_repo']} pull --ff-only, then press Approve.", acts)
            return
        try:
            out = opgates.approve(self.br, gid, h, "telegram", self.gh, prs=prs, strict=False, meta=self.meta)
        except Exception:  # noqa: BLE001
            if not outcome.approval_blockers(self.br, g):
                raise          # not a refusal we can explain: reported as any br failure
            return self._refused(r, g, it, h)
        if out.message == STALE.message:     # closed from the other front end meanwhile
            return self._stale(r)
        if not out.ok:
            return not_merged(out)
        warn = f"\nWarning: {out.warning}" if out.warning else ""
        self.state["gates"].pop(gid, None)
        self._wake(gid)
        self.ch.ack(r, "approved")
        nxt = f" Next: git -C {ex['local_repo']} pull --ff-only" if ex.get("pr") else ""
        self.ch.edit(r.ref, f"Approved: {it.title}.{nxt}{warn}")

    def _wake(self, gid: str | None = None, ref: str | None = None) -> None:
        """Start the runner again for a campaign that gave up waiting on this gate or item (the tick does the same)."""
        opcamp.wake(self._root(), self._launch, gid, ref)

    def _refused(self, r: Reply, g: dict, it: guide.Item, h: str) -> None:
        blockers = outcome.open_blockers(self.br, g)
        self.ch.ack(r, "not approved")
        self.ch.send("Not approved. " + outcome.blocked_words(blockers), ref=r.ref)

    # -- campaign / parked-epic buttons -------------------------------------
    def _root(self) -> Path:
        return self.campaigns_dir or self.meta / "campaigns"

    def _icb(self, ref: str, verb: str, h: str) -> Action | None:
        data = self._cb(ref, verb, h)
        return Action(data, {"A": "Approve campaign", "S": "Start campaign", "s": "Status", "p": "Pause",
                             "u": "Resume", "t": "Retry next campaign", "R": "Retry", "D": "Drop", "W": "Answer", "K": "Accept defaults", "V": "View"}[verb])

    def item_actions(self, it: guide.Item) -> list[Action]:
        root, ref = self._root(), it.ref
        verbs: list[str] = []
        if it.kind == "draft":
            verbs = ["A", "V"]
        elif it.kind == "running":
            verbs = ["s", "p"]
        elif it.kind == "control" and it.extra.get("control") == "paused":
            verbs = ["u"]
        elif it.kind == "parked" and it.extra.get("pstatus") in ("parked", "failed"):
            if it.extra.get("pkind") == "question" and it.extra.get("task"):
                verbs = ["W", "K", "D"]
            else:
                verbs = ["R", "D"]
        elif it.kind == "parked" and it.extra.get("retryable"):
            verbs = ["t"]
        out = []
        for v in verbs:
            h = self._item_hash(root, ref, v)
            if h:
                out.append(self._icb(ref, v, h))
        return out

    def _item_hash(self, root: Path, ref: str, verb: str) -> str | None:
        return opcamp.item_hash(root, ref, verb)

    def _cfg_retry_parked(self) -> bool:
        from campaign import config
        return bool(config.load(self.meta).get("retry_parked"))

    def _default_launch(self, cid: str) -> None:
        opcamp.launch(self.meta, self._root() / cid, cid)

    def _item_action(self, r: Reply, ref: str, verb: str, h: str) -> None:
        root = self._root()
        if verb not in "ASspSutRDWKV" or not NODE_RE.match(ref) or self._item_hash(root, ref, verb) != h:
            return self._rejected(r)
        if verb in ("R", "D", "W", "K"):
            return self._park_action(r, ref, verb)
        if not self.run and verb in ("A", "u", "S"):
            self.ch.ack(r, "unavailable")
            self.ch.send("No campaign runner configured.", ref=r.ref)
            return
        if verb == "V":
            self.ch.ack(r, "sending")
            for chunk in view.split_text(self._draft_words(ref)):
                self.ch.send(chunk, ref=r.ref)
        elif verb == "A":
            opcamp.approve(self.run, ref, self.owner)
            self.ch.ack(r, "approved")
            self._edit_with(r, f"Approved {ref}. Next: start it.", ref, "S")
        elif verb == "S":
            self._launch(ref)
            self.ch.ack(r, "started")
            self._edit_with(r, f"Started {ref} in the background (log: campaigns/{ref}/run.log). Next: watch progress with Status.", ref, "s", "p")
        elif verb == "s":
            self.ch.ack(r, "status")
            self.ch.send(self._status(ref), ref=r.ref)
        elif verb == "p":
            opcamp.pause(root / ref, "paused via telegram\n")
            self.ch.ack(r, "paused")
            self._edit_with(r, f"Paused {ref}. It stops between steps. Next: press Resume when ready.", ref, "u")
        elif verb == "u":
            opcamp.resume(self.run, ref)
            self.ch.ack(r, "resumed")
            self._edit_with(r, f"Resumed {ref}. The next tick continues it (or: campaign run {ref}).", ref, "s", "p")
        elif verb == "t":
            on = self._retry_parked()
            self.ch.ack(r, "retry on" if on else "retry is off")
            self.ch.edit(r.ref, f"{ref}: " + ("retry_parked is on, so the next campaign pulls it again. Nothing else to do." if on else
                                               "retry_parked is OFF in .heliograph/campaign.yaml; set `retry_parked: true` to retry it."))

    def _draft_words(self, cid: str) -> str:
        """A draft campaign in full: every piece of work in it, in words."""
        camp = cstore.load_campaign(self._root() / cid)
        lines = ["A new campaign is waiting for your approval. It would run, in this order:"]
        for n, item in enumerate(camp["items"], 1):
            what = "your approval" if item.get("kind") == "gate" else item.get("stage") or item.get("kind") or "work"
            lines.append(f"{n}. {describe.item_label(item, self._lookup)} ({what})")
        return "\n".join(lines) + "\n\n" + "Press Approve campaign to start it. Left alone, it stays waiting."

    def _epic_name(self, epic: str) -> str:
        return describe.item_label({"id": epic, "epic": epic}, self._lookup)

    def _stopped(self, ref: str) -> tuple[str, str, str] | None:
        """(epic, task, kind) of a stopped campaign item, from the campaign's state."""
        return opparks.stopped(self._root(), ref)

    def _park_action(self, r: Reply, ref: str, verb: str) -> None:
        """Retry / Drop / Answer on a stopped item: the running campaign sees the owner's marker and resumes it."""
        found = self._stopped(ref)
        if not found:
            return self._rejected(r)
        epic, task, kind = found
        if verb in "RD":
            word = "retry" if verb == "R" else "drop"
            with opgates.locked(self.meta):
                if self._acted(ref):
                    return self._rejected(r)
                opparks.mark(self.br, epic, self.owner, word)
            self.ch.ack(r, word)
            self.ch.edit(r.ref, f"{self._epic_name(epic)}: {word} recorded. The campaign picks it up within a minute.")
            self._wake(ref=ref)
            return
        if kind != "question" or not task or self._acted(ref):
            return self._rejected(r)
        if verb == "K":
            self.ch.ack(r, "accepting defaults")
            return self._answer(r, {"answer": task, "item": ref, "epic": epic}, ACCEPT_DEFAULTS)
        self.ch.ack(r, "send your answer")
        msg = self.ch.send("What is your answer?", ref=r.ref, force_reply=True)
        self.state["prompts"][msg] = {"answer": task, "item": ref, "epic": epic}

    def _acted(self, ref: str) -> str | None:
        """What was already done to a stopped item, from the dashboard, by hand or here, and not yet picked up."""
        actor = cconfig.load(self.meta).get("actor", "campaign")
        return opparks.acted(self.br, self._root(), ref, self.owner, actor)

    def _answer(self, r: Reply, p: dict, text: str) -> None:
        self.state["prompts"].pop(r.ref, None)
        with opgates.locked(self.meta):
            if self._acted(p["item"]):
                return self._rejected(r)
            out = opparks.answer(self.br, self.run, p["answer"], self.owner, text, lambda: self._wake(ref=p["item"]))
        if self.run is None:
            self.ch.send("Answer posted; no runner configured to re-dispatch the worker.", ref=r.ref)
        elif out.state:
            self.ch.send(f"Answer posted, but starting the worker again failed: {out.state}. The campaign still resumes this item.", ref=r.ref)
        else:
            self.ch.send("Answer posted and the worker started again. The campaign resumes this item.", ref=r.ref)

    def _edit_with(self, r: Reply, text: str, ref: str, *verbs: str) -> None:
        acts = [a for a in (self._icb(ref, v, self._item_hash(self._root(), ref, v)) for v in verbs
                            if self._item_hash(self._root(), ref, v)) if a]
        self.ch.edit(r.ref, text, acts)

    def _todo_data(self) -> guide.Todo:
        return guide.build_todo(self._root(), self.meta, self.br, self.gh, self.owner, list(self.initiatives),
                                self._retry_parked(), gate_ok=lambda g: in_scope(g, self.initiatives))

    def _send_question(self, n: int, it: guide.Item) -> None:
        """A question in full as its own message(s), split on line breaks; the buttons go on the last one."""
        chunks = view.split_lines(f"{n}. {it.title}\n\n{it.extra['question']}")
        acts = self.item_actions(it) or None
        for i, c in enumerate(chunks):
            self.ch.send(c, acts if i == len(chunks) - 1 else None)

    def _send_item(self, n: int, it: guide.Item) -> None:
        if it.kind == "parked" and it.extra.get("question"):
            return self._send_question(n, it)
        if it.kind == "gate":
            g = self._get(it.ref) or {"id": it.ref, "title": it.title}
            text, acts = self._gate_ui(g, it, gate_hash(g))
            ref = self.ch.send(f"{n}. {text}", acts)
            self.state["refs"][ref] = it.ref
            return
        if it.kind == "parked":
            text = f"{n}. {it.title}"
        elif it.kind == "draft":
            text = f"{n}. {it.title}\n\nTap View to read what is in it, then Approve campaign."
        else:
            text = f"{n}. {it.title}\n" + guide.render_item(it, steps_only=True)
        self.ch.send(text, self.item_actions(it) or None)

    @staticmethod
    def _item_key(it: guide.Item) -> str:
        return hashlib.sha256(f"{it.kind}|{it.ref}".encode()).hexdigest()[:12]

    def _menu(self, t: guide.Todo, page: int = 0) -> tuple[str, list[Action]]:
        """The one /todo message: titles and a button each, PAGE per page."""
        items = [("Needs you now", i) for i in t.needs] + \
            [("Stopped on a bug" if i.extra.get("bug") else "Stopped in this campaign", i) for i in t.stopped]
        tail = ([guide.old_line(t)] if t.old else []) + (
            [f"{t.other_gates} other open gate{'s' if t.other_gates != 1 else ''} not tied to this campaign. /gates to see them"]
            if t.other_gates else [])
        acts: list[Action] = []
        if not items:
            running = next((c["id"] for c, st in guide.current_campaigns(self._root(), self.br, list(self.initiatives))
                            if st.get("status") in ("running", "waiting")), None)
            if running:
                acts = self.item_actions(guide.Item("running", running, "", []))
            head = f"Nothing needs you. {guide.doing_line(self._root(), self.br, list(self.initiatives))}"
            return "\n\n".join([head.strip(), *t.live, *tail]), acts
        pages = (len(items) + PAGE - 1) // PAGE
        page = max(0, min(page, pages - 1))
        lines = [f"To do: {len(items)}. Tap one to see it." + (f" Page {page + 1} of {pages}." if pages > 1 else "")]
        section = None
        for n, (sec, it) in enumerate(items[page * PAGE:(page + 1) * PAGE], page * PAGE + 1):
            if sec != section:
                lines.append(f"\n{sec}")
                section = sec
            lines.append(f"{n}. {clip(it.title, 200)}")
            acts.append(Action(f"t:i:{self._item_key(it)}", clip(f"{n}. {it.extra.get('label') or it.title}", 60), wide=True))
        if page:
            acts.append(Action(f"t:p:{page - 1}", "‹ Previous"))
        if page < pages - 1:
            acts.append(Action(f"t:p:{page + 1}", "Next ›"))
        return "\n\n".join(["\n".join(lines), *t.live, *(["\n".join(tail)] if tail else [])]), acts

    def _menu_action(self, r: Reply, what: str, arg: str) -> None:
        t = self._todo_data()
        if what == "p":
            if not arg.isdigit():
                return self._rejected(r)
            self.ch.ack(r)
            text, acts = self._menu(t, int(arg))
            self.ch.edit(r.ref, text, acts)
            return
        for n, it in enumerate(t.needs + t.stopped, 1):
            if self._item_key(it) == arg:
                self.ch.ack(r)
                return self._send_item(n, it)
        self._rejected(r)

    def todo(self) -> int:
        """One message listing what needs you and what stopped; each item is sent only when its button is pressed."""
        self.approve_merged()
        t = self._todo_data()
        text, acts = self._menu(t)
        self.ch.send(text, acts or None)
        return len(t.needs) + len(t.stopped)

    def parked(self) -> int:
        old = self._todo_data().old
        for chunk in view.split_text(guide.render_parked(old)):
            self.ch.send(chunk)
        return len(old)

    def _text(self, r: Reply) -> None:
        t = r.payload.strip()
        if t.startswith("/"):
            return self._command(t, r)
        p = self.state["prompts"].get(r.ref or "")
        if p and p.get("answer"):
            return self._answer(r, p, t)
        if p:
            with opgates.locked(self.meta):
                g = self._get(p["gate"])
                if not g or g.get("status") != "open" or gate_hash(g) != p["hash"]:
                    del self.state["prompts"][r.ref]
                    self.ch.send("This gate changed, see the new message. Nothing was recorded.", ref=r.ref)
                    return
                opgates.revise(self.br, p["gate"], p["hash"], t, owner=self.owner)
            del self.state["prompts"][r.ref]
            self.state["gates"].pop(p["gate"], None)
            self._wake(p["gate"])
            self.ch.send(f"Sent back for revision: {guide.gate_title(g, guide._epic_of(g), guide.Beads(self.br))}.", ref=r.ref)
            return
        tid = self.state["refs"].get(r.ref or "")
        if tid:
            opgates.comment(self.br, tid, self.actor, f"[via telegram] {t}")
            self.ch.send(f"Comment added to {self._epic_name(tid)}.", ref=r.ref)
            return
        self.ch.send("Reply to a gate message to comment on it, or /help.")

    def _command(self, t: str, r: Reply) -> None:
        cmd, _, arg = t.partition(" ")
        cmd = cmd.split("@", 1)[0].lower()
        arg = arg.strip()
        if cmd == "/help" or cmd == "/start":
            self.ch.send(HELP)
        elif cmd == "/todo":
            self.todo()
        elif cmd == "/parked":
            self.parked()
        elif cmd == "/view":
            if not arg or not ID_RE.match(arg):
                self.ch.send("usage: /view <gate-id>")
            else:
                g = self._get(arg)
                if not g or g.get("status") != "open":
                    self.ch.send(f"No open gate {arg}.")
                else:
                    self._send_view(g, r.ref)
        elif cmd == "/gates":
            if not self.push_gates(force=True):
                self.ch.send("No open gates.")
        elif cmd == "/status":
            self.ch.send(self._status())
        elif cmd == "/pause":
            self.ch.send(self._pause(arg))
        else:
            self.ch.send("Unknown command.\n" + HELP)

    def _lookup(self, iid: str) -> dict | None:
        """beads_lookup for describe: the issue (title, labels) or None; cached per call chain is not needed (small)."""
        try:
            res = self.br("show", iid)
        except Exception:  # noqa: BLE001
            return None
        res = res[0] if isinstance(res, list) and res else res
        return res if isinstance(res, dict) else None

    def _status(self, only: str | None = None) -> str:
        """The current campaign(s) in plain words, else the last 3. Reads campaigns/ directly; ids only as a `(c-...)` suffix."""
        root = self._root()
        ids = cstore.list_ids(root) if root.is_dir() else []
        loaded = []
        for cid in ids:
            try:
                loaded.append((cstore.load_campaign(root / cid), cstore.load_state(root / cid)))
            except Exception:  # noqa: BLE001 - one unreadable campaign must not hide the others
                log.warning("cannot read campaign %s", cid)
        if only:
            loaded = [(c, st) for c, st in loaded if c.get("id") == only]
            if not loaded:
                return f"No such campaign ({only})."
            return "\n\n".join(describe.render_current(c, st, self._lookup, self.now(), self.owner) if describe.is_current(st)
                                else describe.render_recent(c, st, self._lookup) for c, st in loaded)
        beads = guide.Beads(self.br)
        try:
            actor = cconfig.load(self.meta).get("actor", "campaign")
        except Exception:  # noqa: BLE001
            actor = "campaign"

        def now_text(c: dict, st: dict) -> str:
            return describe.render_current(c, guide.annotate(c, st, beads, actor), self._lookup, self.now(), self.owner,
                                           alive=guide.runner_alive(st))

        extra = [f"Also running: {line}" for line in guide.outside_runs(root, beads, list(self.initiatives))]
        cur = [(c, st) for c, st in loaded if describe.is_current(st)]
        if cur:
            out = []
            for c, st in cur:
                out.append(now_text(c, st) + ("" if guide.runner_alive(st) else "\nThe campaign is not running."))
            return "\n\n".join(out + extra)
        last = sorted(loaded, key=lambda cs: cs[0].get("created") or cs[0].get("id", ""))[-3:][::-1]
        return "\n\n".join(["No campaign running.", *extra, *(describe.render_recent(c, st, self._lookup) for c, st in last)])

    def _pause(self, cid: str) -> str:
        if not cid or not ID_RE.match(cid):
            return "usage: /pause <campaign-id>"
        if not self.campaigns_dir or not (self.campaigns_dir / cid).is_dir():
            return f"no such campaign: {cid}"
        opcamp.pause(self.campaigns_dir / cid, "paused via telegram\n")
        return f"Paused {cid}."

    def step(self) -> int:
        """One poll cycle: handle replies; returns the number handled."""
        rs = self.ch.poll()
        for r in rs:
            self.handle(r)
        return len(rs)
