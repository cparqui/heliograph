"""What a card shows so the owner can decide, and the buttons on it.

Each button's hash is taken from the same read as the text beside it, so a press on anything that moved on since is
refused. A card is plain data; app.py renders it.
"""
from __future__ import annotations

import json
import logging
import re

from campaign import guide, store
from channels import describe, view
from ops import campaigns as opcamp, gates as opgates, parks as opparks

from .actions import (Actions, campaign_hash, campaign_verbs, changed_since_approval, gate_prs, park_hash, park_verbs,
                      finished_campaign, under, waiting_file, waiting_hash, waits_on)
from .model import clean

log = logging.getLogger(__name__)
# minor choices: how much of a document or comment a card holds, and how many comments
DOC_LIMIT = 500_000     # the whole document is shown; this only guards against a runaway file
COMMENTS = 3


def cut(text: str, n: int = DOC_LIMIT) -> str:
    text = clean(text)
    return text if len(text) <= n else text[:n] + "\n… (cut; the rest is in the file)"


def button(verb: str, ref: str, h: str) -> dict:
    return {"verb": verb, "ref": ref, "h": h}


def campaign_buttons(root, cid: str) -> list[dict]:
    return [button(v, cid, h) for v in campaign_verbs(root, cid) if (h := campaign_hash(root, cid, v))]


def park_buttons(root, ref: str) -> list[dict]:
    return [button(v, ref, h) for v in park_verbs(root, ref) if (h := park_hash(root, ref, v))]


class Builder:
    def __init__(self, v, actions: Actions):
        """`v` is the request's View (the project data already loaded)."""
        self.v, self.a = v, actions
        self.br = v.p.br

    def card(self, t: dict) -> dict:
        """A Todo item with its context and buttons. A part that cannot be read is reported, not fatal."""
        ref = str(t["ref"])
        c = {"ref": ref, "kind": t["kind"], "badge": t["kind"], "head": f"{ref} [{t['kind']}] {t['title']} "
             f"(unblocks {t.get('unblocks') or 0})", "desc": "", "lines": [], "blocks": [], "buttons": [],
             "prs": [], "steps": [str(s) for s in t.get("steps") or []]}
        lines = str(self.v.issues.get(ref, {}).get("description") or "").split("\n")
        # the first line that says something: a markdown heading does not
        c["desc"] = next((x.strip() for x in lines if x.strip() and not x.lstrip().startswith("#")), "")
        fill = {"gate": self._gate, "draft": self._campaign, "control": self._campaign, "running": self._campaign,
                "parked": self._park, "waiting": self._worker}.get(t["kind"])
        try:
            if fill:
                fill(c, t)
        except (Exception, SystemExit) as e:  # noqa: BLE001 - one broken file must not take the page down
            log.warning("cannot build the card for %s", ref, exc_info=True)
            c["lines"].append(f"Could not read the details: {str(e)[:200]}")
        return c

    def _belonging(self, epic: str | None, gid: str | None = None) -> list[str]:
        """Campaign, and the agent and dispatch that last worked under this epic. A campaign belongs when it awaits or
        recorded the gate `gid`, or holds the epic or a parent of it."""
        recorded, holding = [], []
        for cid, d in self.v.camps.items():
            try:
                if gid and waits_on(d["state"], gid):
                    recorded.append(cid)
                elif epic and not d["run"] and under(epic, self.v.epics_of(d)):
                    holding.append(cid)
            except Exception:  # noqa: BLE001 - one broken campaign must not take the card's buttons with it
                log.warning("cannot read campaign %s", cid, exc_info=True)
        # minor choice: at most two, those that name the gate itself last so that they are kept
        camps = [f"Campaign: {cid}" for cid in (holding + recorded)[-2:]]
        if not epic:
            return camps
        out = [f"Epic: {self.v.row(epic)}", *camps]
        runs = sorted(k for k, x in self.v.runs.items()
                      if x.get("epic_id") == epic or str(x.get("task_id") or "").startswith(epic + "."))
        if runs:
            out.append(f"Produced by: {self.v.runs[runs[-1]].get('worker', '?')}, dispatch {runs[-1]}")
        return out

    def _comments(self, c: dict, issue: dict) -> None:
        said = [f"{x.get('author')}: {x.get('text')}" for x in issue.get("comments") or [] if isinstance(x, dict)]
        if said:
            c["blocks"].append(("Recent comments, newest first", cut("\n\n".join(reversed(said[-COMMENTS:])))))

    def _title(self, repo: str, n: str) -> str:
        try:
            got = json.loads(self.a.view_gh(["pr", "view", n, "--json", "title", "-R", repo]) or "{}")
            return str((got or {}).get("title") or "")
        except (ValueError, AttributeError):
            return ""

    def _gate(self, c: dict, t: dict) -> None:
        gid = c["ref"]
        g = opgates.current(self.br, gid)
        if not g or g.get("status") != "open":
            return
        docs, note = self.a.documents(g)     # one read for what is shown and for the buttons' hash
        kids = self.a.child_epics(g, self.br)
        h = opgates.shown_hash(g, docs, note, kids)
        it = self.a.gate_item(g, self.br)
        ex, kind = it.extra, view.gate_kind(g)
        labels = [x for x in g.get("labels") or [] if str(x).startswith("gate:")]
        c["badge"] = "feature charter" if kind == "feature-charter" else clean(labels[0]) if labels else "gate"
        c["steps"] = list(it.steps) + [s for s in c["steps"] if s.startswith("Unblocks:")]
        c["lines"] += self._belonging(g.get("parent") or guide._epic_of(g), gid)
        if ex.get("note"):
            c["lines"].append(ex["note"])
        c["blocks"].append(("What is being decided", cut(view.decision_text({**g, "comments": []}))))
        c["blocks"] += [(d.name, cut(d.text)) for d in docs]
        if kids:
            c["blocks"].append(("Child epics", cut("\n".join(
                f"{x['id']} [{x.get('status', '?')}] {x.get('title', '')}" for x in kids))))
        if note:
            c["lines"].append(note)
        self._comments(c, g)
        merged = True
        if kind == "build":
            prs = gate_prs(it, g, self.a.pr_hint(gid))
            states = []
            for repo, n in prs:
                info = guide.pr_info(self.a.view_gh, repo, n) or {}
                states.append(info.get("state"))
                title = self._title(repo, n)
                c["lines"].append(f"PR #{n}{': ' + title if title else ''} — state {info.get('state') or 'unknown (gh unavailable)'}, "
                                  f"mergeable {str(info.get('mergeable') or 'unknown').lower()}")
            merged = bool(prs) and all(s == "MERGED" for s in states)
            links = prs or opgates.covered_prs(g) or ([(ex["pr_repo"], ex["pr"])] if ex.get("pr") else [])
            c["prs"] = [(f"https://github.com/{repo}/pull/{n}", f"Open PR #{n}" + (f" ({repo})" if len(links) > 1 else ""))
                        for repo, n in links]
            if not prs:
                c["lines"].append("The merge cannot be checked: link every PR on this gate (see Do it by hand).")
            else:
                c["buttons"].append(button("check-merged", gid, h))
        if ex.get("blocked"):
            from campaign import outcome
            c["lines"].append(outcome.blocked_words(ex["blocked"]))
        elif merged:
            c["buttons"].insert(0, button("approve", gid, h))
        c["buttons"] += [button("revise", gid, h), button("comment", gid, h)]

    def _campaign(self, c: dict, t: dict) -> None:
        root, cid = self.a.root(), c["ref"]
        buttons = campaign_buttons(root, cid)     # before the text is read: a change in between is then refused
        if note := changed_since_approval(root, cid):
            c["lines"].append(note)
        camp = store.load_campaign(root / cid)
        c["badge"] = {"draft": "draft campaign", "control": "paused campaign"}.get(c["kind"], "campaign")
        lookup = self.v.issues.get
        c["blocks"].append(("What it would run, in order", cut("\n".join(
            f"{n}. {describe.item_label(item, lookup)} "
            f"({'your approval' if item.get('kind') == 'gate' else item.get('stage') or item.get('kind') or 'work'})"
            for n, item in enumerate(camp["items"], 1)))))
        c["buttons"] += buttons

    def _park(self, c: dict, t: dict) -> None:
        root, ref = self.a.root(), c["ref"]
        c["badge"] = "parked item"
        # hashes first, then the text from the record as it is now (the Todo item may be older than it): a change in
        # between is refused on press
        buttons = park_buttons(root, ref)
        found = opparks.stopped(root, ref)
        if not found:
            return
        epic, task, kind = found
        rec = (guide.resolve_ref(root, ref) or ("", {}))[1]
        reason = str(rec.get("reason") or rec.get("summary") or "").strip()
        question = ((guide.question_of(rec) or reason or "The agent asked a question (no text recorded).")
                    if kind == "question" else None)
        errors = re.findall(r"(?m)^.*?\b(error: .+)$", reason) if re.search(r"(?m)^\s*Usage: ", reason) else []
        meaning, fix, _ = guide.park_fix(re.sub(r"(?m)^\s*Usage: .*$", "", str(rec.get("reason") or "")), epic,
                                         self.a.owner(), False, rec.get("kind"))
        if kind == "crash":
            meaning = "a bug in the campaign code; retrying will not help until it is fixed"
        if errors:     # the heading and steps made from the raw text say the wrong thing
            label = c["head"].split(": ", 1)[0]
            c["head"] = f"{label}: {errors[0][:120]} (unblocks {t.get('unblocks') or 0})"
            reason = errors[0]
            c["steps"] = [f"Why: {reason}", *fix, *[s for s in c["steps"] if s.startswith("Unblocks:")]]
        c["steps"] = [f"The agent asks:\n{question}" if s.startswith("The agent asks:") and question else
                      f"Why: {meaning if kind == 'crash' else reason[:200]}" if s.startswith("Why:") else s
                      for s in c["steps"]]
        c["lines"] += self._belonging(epic)
        c["lines"].append(f"Why it stopped: {meaning}")
        if cid := finished_campaign(root, ref):
            c["lines"].append(f"Campaign {cid} has finished, so no runner will retry this or read an answer. To run it "
                              "again, set `retry_parked: true` in .heliograph/campaign.yaml so the next campaign picks "
                              "it up. Drop takes it off this list.")
        runs = sorted(k for k, x in self.v.runs.items() if x.get("task_id") == task and task)
        c["lines"].append(describe.failure_text(errors[0] if errors else rec.get("reason") or rec.get("summary"),
                                                self.v.runs[runs[-1]].get("log") if runs else None))
        if question:
            c["blocks"].append(("The agent asks", cut(question)))
        if task or epic:
            self._comments(c, opgates.current(self.br, task or epic) or {})
        did = self.a.acted(self.br, ref)
        if did:
            c["lines"].append(f"Already done: {did}. The campaign has not picked it up yet.")
        else:
            c["buttons"] += buttons

    def _worker(self, c: dict, t: dict) -> None:
        c["badge"] = "waiting worker"
        f = waiting_file(self.a.meta, c["ref"])
        d = self.v.runs.get(c["ref"], {})
        c["lines"] += [f"{d.get('worker', '?')} on {d.get('task_id', '?')}", *self._belonging(d.get("epic_id"))]
        if f:
            c["blocks"].append(("Why", cut(f.read_text(errors="replace"), 1000)))
            c["buttons"].append(button("resume-worker", c["ref"], waiting_hash(f)))
