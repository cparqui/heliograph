"""Plain-language wording for campaign items and campaigns (no beads ids, no tracebacks).

`describe_item(item, beads_lookup)` is the one place that turns a campaign node + its run record into words, so
/status and the watcher's PARKED / FAILED / DONE messages say the same thing.

* `item`: the node from campaign.yaml (`id`, `kind`, `stage`, `epic`, `title`, `roadmap`, `after`) merged with its
  record from state.json (`status`, `summary`, `reason`, `awaiting`, optional `round` / `max_rounds`, `worker`,
  `blocked_by`): `{**node, **state["items"].get(id, {})}`.
* `beads_lookup(id) -> dict | None`: the beads issue (`title`, `labels`), or None when unknown. Only the epic's title
  and its `roadmap:<id>` label are used; a lookup that raises is treated as unknown.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Callable

Lookup = Callable[[str], "dict | None"]

STAGE_WORDS = {"plan": "the plan", "charter": "the charter"}
ID_PREFIX = re.compile(r"^\s*[\[(]?[a-z][a-z0-9]*(?:-[a-z0-9]+)*-[a-z0-9]{2,}(?:\.\d+)*[\])]?\s*[:\-–—]\s*", re.I)
ID_SUFFIX = re.compile(r"\s*[\[(][a-z][a-z0-9]*(?:-[a-z0-9]+)+(?:\.\d+)*[\])]\s*$", re.I)
STAGE_TAIL = re.compile(r"\s+[—–-]\s+(plan|charter)(?: approved)?\s*$")
TERMINAL = ("done", "parked", "failed")


def split_id(item_id: str) -> tuple[str, str | None]:
    """'pl-x-1#plan-gate' -> ('pl-x-1', 'plan-gate'); an id without a suffix has stage None."""
    epic, _, stage = item_id.partition("#")
    return epic, (stage or None)


def clean_title(title: str | None) -> str:
    """Drop a leading/trailing beads id and the ' - plan' / ' - charter approved' tail the puller appends."""
    t = (title or "").strip()
    t = STAGE_TAIL.sub("", t)
    t = ID_PREFIX.sub("", t)
    return ID_SUFFIX.sub("", t).strip()


def _lookup(beads_lookup: Lookup | None, iid: str | None) -> dict:
    if not beads_lookup or not iid:
        return {}
    try:
        got = beads_lookup(iid)
    except Exception:  # noqa: BLE001 - wording must never fail because beads is down
        return {}
    got = got[0] if isinstance(got, list) and got else got
    return got if isinstance(got, dict) else {}


def roadmap_of(item: dict, issue: dict) -> str | None:
    for l in issue.get("labels") or []:
        if str(l).startswith("roadmap:"):
            return str(l)[len("roadmap:"):] or None
    return item.get("roadmap") or None


def norm_rm(rm: str) -> str:
    """Roadmap ids read 'A0.3', but the beads label may say 'A0-3': one spelling, dots."""
    return re.sub(r"(?<=\d)-(?=\d)", ".", rm.strip())


def roadmap_id(item: dict, issue: dict | None = None) -> str | None:
    rm = roadmap_of(item, issue or {})
    return norm_rm(rm) if rm else None


def _has_id(title: str, rm: str) -> bool:
    return bool(re.match(rf"\s*[\[(]?{re.escape(rm)}(?![\w.])", title, re.I)) or rm.lower() in title.lower()


def item_label(item: dict, beads_lookup: Lookup | None = None) -> str:
    """The epic's title (from beads, else the node title), prefixed with its roadmap id: 'E3: Charter drafting'."""
    epic = item.get("epic") or split_id(str(item.get("id", "")))[0]
    issue = _lookup(beads_lookup, epic)
    title = clean_title(issue.get("title") or item.get("title") or epic)
    rm = roadmap_id(item, issue)
    if rm and not _has_id(title, rm):
        title = f"{rm}: {title}"
    return title


item_title = item_label     # earlier name, kept for callers


def short_reason(text: str | None, limit: int = 120) -> str:
    """One short line. For a traceback: its last line (the exception). Never a stack."""
    lines = [l.strip() for l in str(text or "").splitlines() if l.strip()]
    if not lines:
        return ""
    last = lines[-1]
    if lines[0].startswith("Traceback") or any(l.startswith('File "') for l in lines):
        last = next((l for l in reversed(lines) if not l.startswith(("File ", "^", "~")) and not l.startswith("Traceback")), last)
    return last if len(last) <= limit else last[: limit - 1] + "…"


def failure_text(reason: str | None, log_path: Any = None) -> str:
    """What to send for a failure: the last exception line and where the details are. Never a traceback."""
    out = short_reason(reason) or "failed"
    return out + (f"\ndetails: {log_path}" if log_path else "")


def _blocked_until(item: dict, beads_lookup: Lookup | None) -> str:
    dead = item.get("blocked_by")
    if not dead:
        m = re.match(r"blocked-by (\S+)", str(item.get("reason") or item.get("summary") or ""))
        dead = m.group(1) if m else None
    if not dead:
        return "blocked"
    epic, stage = split_id(dead)
    issue = _lookup(beads_lookup, epic)
    name = item_title({"id": dead, "epic": epic, "title": epic}, beads_lookup) if issue else epic
    what = {"plan": "plan", "plan-gate": "plan approval", "charter": "charter", "charter-gate": "charter approval"}.get(stage or "")
    return f"blocked until {name}{' ' + what if what else ''} is done"


def describe_words(item: dict, beads_lookup: Lookup | None = None, kids: list[dict] | None = None) -> str:
    """What the item is doing now, in words. `kids`: its child epics (see `_kids`), for an umbrella node."""
    if item.get("words"):                # set from live state (queued, running since, interrupted)
        return item["words"]
    status = item.get("status") or "pending"
    if status == "retry_wait" and item.get("told"):   # e.g. a failed run whose fix is under way
        return item["told"]
    kind = item.get("kind")
    stage = item.get("stage") or split_id(str(item.get("id", "")))[1]
    stage = (stage or "").replace("-gate", "") or None
    is_gate = kind == "gate" or str(item.get("id", "")).endswith("-gate")
    what = STAGE_WORDS.get(stage or "", "it")

    if status == "done" and stage in ("plan", "charter") and not is_gate:
        return f"{stage} drafted, not the same as built"
    if status == "done" and kids and any(k["state"] != "done" for k in kids):
        return waiting_for_children(item, kids, beads_lookup)
    if status == "done":
        return "done" if not (item.get("awaiting") and kind not in ("gate",) and not item.get("stage")) else "done, waiting for you to approve it"
    if status in ("parked", "failed"):
        if kind == "question":
            return "waiting for your answer"
        why = short_reason(item.get("reason") or item.get("summary"))
        return f"stopped: {why}" if why else "stopped"
    if status == "blocked":
        return _blocked_until(item, beads_lookup)
    if is_gate:
        if status in ("waiting", "in_progress") or item.get("awaiting"):
            return f"waiting for your approval of {what}" if stage else "waiting for your approval"
        return f"will ask for your approval of {what} once it is ready" if stage else "will ask for your approval"
    if status == "paused":
        return "paused"
    if status == "waiting":
        return "waiting for your approval"
    if kind == "plan" or stage == "plan":
        w = item.get("worker")
        return ("plan being drafted" + (f" by {w}" if w else "")) if status == "in_progress" else "plan not started yet"
    if kind == "charter" or stage == "charter":
        return "drafting its charter" if status == "in_progress" else "charter not started yet"
    if status == "in_progress":
        rnd, mx = item.get("round"), item.get("max_rounds")
        if kind == "experiment" and rnd:
            return f"running round {rnd}" + (f" of {mx}" if mx else "")
        return "running" if kind == "experiment" else "being built" if kind == "build" else "in progress"
    return "not started yet"


def describe_item(item: dict, beads_lookup: Lookup | None = None) -> str:
    """One plain line: '<title>: <what it is doing now>' (no beads ids, never a traceback)."""
    return f"{item_title(item, beads_lookup)}: {describe_words(item, beads_lookup)}"


# -- campaigns ----------------------------------------------------------------

def parse_iso(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def fmt_duration(sec: float) -> str:
    m = max(0, int(sec // 60))
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def fmt_when(ts: float | None) -> str:
    return time.strftime("%-d %b %H:%M", time.gmtime(ts)) if ts else "unknown time"


def initiative_of(camp: dict, beads_lookup: Lookup | None) -> str | None:
    if camp.get("initiative"):
        return str(camp["initiative"])
    for it in camp.get("items") or []:
        for l in _lookup(beads_lookup, it.get("epic")).get("labels") or []:
            if str(l).startswith("initiative:"):
                return str(l)[len("initiative:"):]
    return None


def campaign_name(camp: dict, st: dict, beads_lookup: Lookup | None) -> str:
    """'Amoeba campaign, 16 Dec 16:05': initiative (first segment, capitalised) + start time. Never the id."""
    ini = initiative_of(camp, beads_lookup)
    head = ini.split("-")[0].capitalize() if ini else "Campaign"
    ts = parse_iso(st.get("started") or camp.get("created") or st.get("drafted"))
    return f"{head} campaign, {fmt_when(ts)}"


CURRENT = ("running", "waiting", "paused")


def is_current(st: dict) -> bool:
    """Running, waiting on gates, paused, or halted only because it waited too long for a human."""
    return st.get("status") in CURRENT or (st.get("status") == "halted" and (st.get("halted") or {}).get("reason") == "awaiting human")


def _views(camp: dict, st: dict) -> list[dict]:
    return [{**n, **(st.get("items") or {}).get(n.get("id") or n["epic"], {})} for n in camp.get("items") or []]


def _epics(views: list[dict]) -> list[list[dict]]:
    """Nodes grouped by epic, in campaign order."""
    groups: dict[str, list[dict]] = {}
    for v in views:
        groups.setdefault(v.get("epic") or split_id(str(v.get("id", "")))[0], []).append(v)
    return list(groups.values())


def _stage_of(v: dict) -> str | None:
    return (v.get("stage") or split_id(str(v.get("id", "")))[1] or "").replace("-gate", "") or None


def _is_gate(v: dict) -> bool:
    return v.get("kind") == "gate" or str(v.get("id", "")).endswith("-gate")


def _parts(vs: list[dict]) -> tuple[str | None, dict | None, dict | None, dict | None]:
    """(stage name, stage node, its gate node, the epic's own node) of one epic."""
    main = next((v for v in vs if not _stage_of(v) and not _is_gate(v)), None)
    for st in ("plan", "charter"):
        n = next((v for v in vs if _stage_of(v) == st and not _is_gate(v)), None)
        g = next((v for v in vs if _stage_of(v) == st and _is_gate(v)), None)
        if n or g:
            return st, n, g, main
    return None, None, None, main


def _status(v: dict | None) -> str:
    return (v or {}).get("status") or "pending"


def _child_ids(v: dict | None) -> list[str]:
    return [str(a)[len("child:"):] for a in (v or {}).get("artifacts") or [] if str(a).startswith("child:")]


def _kids(main: dict | None, views: list[dict] | None, beads_lookup: Lookup | None, _seen: frozenset = frozenset()) -> list[dict] | None:
    """Child epics of an umbrella node as [{'id','kind','state'}]; None when the node has no children."""
    ids = _child_ids(main)
    if not ids:
        return None
    groups = {(_epic_id(g[0])): g for g in _epics(views or [])}
    out = []
    for cid in ids:
        issue = _lookup(beads_lookup, cid)
        vs = groups.get(cid)
        if issue.get("status") == "closed":
            state = "done"
        elif vs is not None and cid not in _seen:
            state = _group_state_seen(vs, views, beads_lookup, _seen | {cid})
        else:
            state = "waiting"
        kind = next((str(l)[len("kind:"):] for l in issue.get("labels") or [] if str(l).startswith("kind:")), None) \
            or (vs[-1].get("kind") if vs else None)
        out.append({"id": cid, "kind": kind, "state": state})
    return out


def _epic_id(v: dict) -> str:
    return v.get("epic") or split_id(str(v.get("id", "")))[0]


def _group_state_seen(vs, views, beads_lookup, seen) -> str:
    if _epic_done(vs, views, beads_lookup, seen):
        return "done"
    return "stopped" if _epic_stopped(vs) else ("running" if any(_status(v) in ("in_progress", "waiting") for v in vs) else "waiting")


def waiting_for_children(item: dict, kids: list[dict], beads_lookup: Lookup | None = None) -> str:
    """`waiting for the 3 build epics of Phase 0 to finish (1 of 3 running, 2 stopped)`."""
    n = len(kids)
    kinds = {k["kind"] for k in kids if k["kind"]}
    kind = f"{next(iter(kinds))} " if len(kinds) == 1 else ""
    count = {s: sum(k["state"] == s for k in kids) for s in ("done", "running", "stopped", "waiting")}
    parts = []
    if count["running"]:
        parts.append(f"{count['running']} of {n} running")
    if count["done"]:
        parts.append(f"{count['done']} of {n} done")
    if count["stopped"]:
        parts.append(f"{count['stopped']} stopped")
    if count["waiting"]:
        parts.append(f"{count['waiting']} not started" if parts else "none started")
    return f"waiting for the {n} {kind}epic{'s' if n != 1 else ''} of {item_label(item, beads_lookup)} to finish ({', '.join(parts)})"


def _epic_done(vs: list[dict], views: list[dict] | None = None, beads_lookup: Lookup | None = None, _seen: frozenset = frozenset()) -> bool:
    st, n, g, main = _parts(vs)
    if main:
        if _status(main) == "done" and _child_ids(main):
            kids = _kids(main, views, beads_lookup, _seen)
            if kids and any(k["state"] != "done" for k in kids):
                return False
        return _status(main) == "done" and not (main.get("awaiting") and not st)
    return bool(n) and _status(n) == "done" and (not g or _status(g) == "done")


def _epic_stopped(vs: list[dict]) -> bool:
    return any(_status(v) in ("parked", "failed") for v in vs)


def _counts(views: list[dict], beads_lookup: Lookup | None = None) -> tuple[int, int, int]:
    """(done, stopped, total) over epics: stage and gate nodes of one epic are one epic."""
    eps = _epics(views)
    return sum(_epic_done(e, views, beads_lookup) for e in eps), sum(_epic_stopped(e) for e in eps), len(eps)


def _epic_words(vs: list[dict], views: list[dict] | None = None, beads_lookup: Lookup | None = None) -> str | None:
    """`_stage_words`, plus since when the running step has been going (set from live state)."""
    words = _stage_words(vs, views, beads_lookup)
    since = next((v["since"] for v in vs if v.get("since")), None)
    return f"{words} since {since}" if words and since else words


def _stage_words(vs: list[dict], views: list[dict] | None = None, beads_lookup: Lookup | None = None) -> str | None:
    """The furthest stage the epic has reached, in words; None when nothing has started (it is waiting)."""
    st, n, g, main = _parts(vs)
    bad = next((v for v in vs if _status(v) in ("parked", "failed")), None)
    if bad:
        return describe_words(bad, None)
    live = next((v["words"] for v in vs if v.get("words")), None)
    if live:
        return live
    mk = (main or {}).get("kind")
    kids = _kids(main, views, beads_lookup) if main and _status(main) == "done" else None
    if kids and any(k["state"] != "done" for k in kids):
        wait = waiting_for_children(main, kids, beads_lookup)
        return f"{st} approved, build in progress, {wait}" if st else wait
    if main and _status(main) == "done":
        return "done"
    if st and g and _status(g) == "done":
        word = "experiment" if mk == "experiment" else "build"
        ms = _status(main)
        if ms == "in_progress":
            rnd, mx = main.get("round"), main.get("max_rounds")
            run = f"running round {rnd}" + (f" of {mx}" if mx else "") if (mk == "experiment" and rnd) else "running"
            return f"{st} approved, {word} {run}" if run == "running" else f"{st} approved, {run}"
        if ms == "paused":
            return f"{st} approved, {word} paused"
        if ms == "waiting":
            return f"{st} approved, {word} waiting for your approval"
        return f"{st} approved, {word} not started yet" if main else f"{st} approved"
    if st:
        gs, ns = _status(g), _status(n)
        if gs in ("waiting", "in_progress") or (g or {}).get("awaiting") or ns == "done" or (n or {}).get("awaiting"):
            return f"{st} waiting for your approval"
        if ns == "in_progress":
            return f"{st} being drafted"
        return None
    ms = _status(main)
    if ms == "in_progress":
        rnd, mx = main.get("round"), main.get("max_rounds")
        return (f"running round {rnd}" + (f" of {mx}" if mx else "")) if (mk == "experiment" and rnd) else \
            "running" if mk == "experiment" else "being built" if mk == "build" else "in progress"
    return "paused" if ms == "paused" else "waiting for your approval" if ms == "waiting" else None


def _epic_label(vs: list[dict], beads_lookup: Lookup | None) -> str:
    _, _, _, main = _parts(vs)
    return item_title(main or vs[0], beads_lookup)


def _waiting_id(vs: list[dict], beads_lookup: Lookup | None) -> str:
    v = vs[0]
    rm = roadmap_id(v, _lookup(beads_lookup, v.get("epic") or split_id(str(v.get("id", "")))[0]))
    return rm or _epic_label(vs, beads_lookup)


def is_question(v: dict) -> bool:
    return v.get("status") in ("parked", "failed") and v.get("kind") == "question"


def human_asks(st: dict, beads_lookup: Lookup | None = None, owner: str | None = None, camp: dict | None = None) -> int:
    """Things the owner must act on: open gates plus agent questions (stopped items of kind `question`; they need `camp`).
    Open gates: A node that waits for child epics or other nodes is not one; neither is a
    gate that is closed or assigned to someone else. A gate beads does not know is counted (it cannot be ruled out)."""
    n = 0
    if camp:
        for vs in _epics(_views(camp, st)):
            if any(is_question(v) for v in vs) and _lookup(beads_lookup, _epic_id(vs[0])).get("status") != "closed":
                n += 1
    if st.get("status") not in ("waiting", "halted"):
        return n
    for gid in {e.get("gate") for e in st.get("awaited") or [] if e.get("gate")}:
        issue = _lookup(beads_lookup, gid)
        if issue.get("status") == "closed" or (owner and issue.get("assignee") not in (None, "", owner)):
            continue
        n += 1
    return n


def render_current(camp: dict, st: dict, beads_lookup: Lookup | None, now: float, owner: str | None = None,
                   alive: bool = True) -> str:
    views = _views(camp, st)
    done, stopped, total = _counts(views, beads_lookup)
    asks = human_asks(st, beads_lookup, owner, camp)
    stopped -= sum(any(is_question(v) for v in vs) for vs in _epics(views))      # a question is an ask, not a stop
    state = {"running": "running", "waiting": "running", "paused": "paused", "halted": "waiting for you"}[st["status"]]
    if not alive:
        state = "not running"
    t0 = parse_iso(st.get("started"))
    head = f"{campaign_name(camp, st, beads_lookup)}: {state}"
    if t0 and alive and st["status"] in ("running", "waiting"):
        head += f" {fmt_duration(now - t0)}"
    head += f", {done} of {total} done"
    if stopped:
        head += f", {stopped} stopped"
    if asks:
        head += f", {asks} thing{'s' if asks != 1 else ''} need{'' if asks != 1 else 's'} you"
    lines, waiting = [head], []
    for vs in _epics(views):
        words = _epic_words(vs, views, beads_lookup)
        if words is None:
            waiting.append(_waiting_id(vs, beads_lookup))
        else:
            lines.append(f"- {_epic_label(vs, beads_lookup)}: {words}")
    if waiting:
        lines.append(f"- Waiting for earlier steps ({len(waiting)}): {', '.join(waiting)}")
    lines.append(f"({camp['id']})")
    return "\n".join(lines)


def _needs_owner(views: list[dict], st: dict, beads_lookup: Lookup | None) -> str:
    for v in views:
        if v.get("status") in ("parked", "failed"):
            return f"Needs you: look at {item_title(v, beads_lookup)} ({describe_words(v, beads_lookup)})."
    if st.get("status") == "draft":
        return "Needs you: approve it to start."
    if st.get("status") == "approved":
        return "Needs you: start it."
    if is_current(st):
        return "Needs you: approvals are pending."
    return "Nothing needs you."


def render_recent(camp: dict, st: dict, beads_lookup: Lookup | None) -> str:
    views = _views(camp, st)
    done, stopped, total = _counts(views, beads_lookup)
    ended = parse_iso(st.get("finished") or (st.get("halted") or {}).get("at"))
    verb = {"done": "finished", "halted": "stopped", "rejected": "was rejected", "draft": "was drafted", "approved": "was approved"}.get(st.get("status"), "ended")
    when = fmt_when(ended or parse_iso(st.get("drafted") or camp.get("created")))
    body = f"{campaign_name(camp, st, beads_lookup)} {verb} {when}: {done} of {total} items finished" + (f", {stopped} stopped" if stopped else "") + "."
    return f"{body} {_needs_owner(views, st, beads_lookup)} ({camp['id']})"
