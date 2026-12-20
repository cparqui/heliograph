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


def item_title(item: dict, beads_lookup: Lookup | None = None) -> str:
    """The epic's title (from beads, else the node title), prefixed with its roadmap id: 'E3: Charter drafting'."""
    epic = item.get("epic") or split_id(str(item.get("id", "")))[0]
    issue = _lookup(beads_lookup, epic)
    title = clean_title(issue.get("title") or item.get("title") or epic)
    rm = roadmap_of(item, issue)
    if rm and rm.lower() not in title.lower():
        title = f"{rm}: {title}"
    return title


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


def describe_words(item: dict, beads_lookup: Lookup | None = None) -> str:
    """What the item is doing now, in words."""
    status = item.get("status") or "pending"
    kind = item.get("kind")
    stage = item.get("stage") or split_id(str(item.get("id", "")))[1]
    stage = (stage or "").replace("-gate", "") or None
    is_gate = kind == "gate" or str(item.get("id", "")).endswith("-gate")
    what = STAGE_WORDS.get(stage or "", "it")

    if status == "done":
        return "done" if not (item.get("awaiting") and kind not in ("gate",) and not item.get("stage")) else "done, waiting for you to approve it"
    if status in ("parked", "failed"):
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


def _counts(views: list[dict]) -> tuple[int, int, int]:
    """(done, stopped, total) over the real work items: stage nodes count, gate nodes do not."""
    work = [v for v in views if v.get("kind") != "gate"]
    return (sum(v.get("status") == "done" for v in work), sum(v.get("status") in ("parked", "failed") for v in work), len(work))


def render_current(camp: dict, st: dict, beads_lookup: Lookup | None, now: float) -> str:
    views = _views(camp, st)
    done, stopped, total = _counts(views)
    asks = len({e.get("gate") or e.get("node") for e in st.get("awaited") or []}) if st.get("status") in ("waiting", "halted") else 0
    state = {"running": "running", "waiting": "running", "paused": "paused", "halted": "waiting for you"}[st["status"]]
    t0 = parse_iso(st.get("started"))
    head = f"{campaign_name(camp, st, beads_lookup)}: {state}"
    if t0 and st["status"] in ("running", "waiting"):
        head += f" {fmt_duration(now - t0)}"
    head += f", {done} of {total} done"
    if stopped:
        head += f", {stopped} stopped"
    if asks:
        head += f", waiting on you for {asks} approval{'s' if asks != 1 else ''}"
    lines = [head] + [f"- {describe_item(v, beads_lookup)}" for v in views
                      if v.get("kind") != "gate" or v.get("status") in ("waiting", "in_progress", "parked", "failed")]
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
    done, stopped, total = _counts(views)
    ended = parse_iso(st.get("finished") or (st.get("halted") or {}).get("at"))
    verb = {"done": "finished", "halted": "stopped", "rejected": "was rejected", "draft": "was drafted", "approved": "was approved"}.get(st.get("status"), "ended")
    when = fmt_when(ended or parse_iso(st.get("drafted") or camp.get("created")))
    body = f"{campaign_name(camp, st, beads_lookup)} {verb} {when}: {done} of {total} items finished" + (f", {stopped} stopped" if stopped else "") + "."
    return f"{body} {_needs_owner(views, st, beads_lookup)} ({camp['id']})"
