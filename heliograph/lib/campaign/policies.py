"""Continuation policies: given an idle driver and a draft next campaign, decide start / wait / reject.

All policies share one interface so they can be compared across campaigns:
    policy.evaluate(env) -> Decision
manual   wait for `campaign approve` (nothing automatic)
gate     file a `gate:campaign-next` gate task; closing it `approved: ...` starts, `revise: ...` rejects
timeout  like gate, but auto-approve after timeout_h with no veto
auto     start immediately, within max_campaigns_per_day
Channels (Telegram etc.) only need to close/comment on the gate; the policies never talk to them.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import store
from .config import initiatives
from .decisions import DecisionLog, iso


@dataclass
class Decision:
    action: str          # start | wait | reject
    reason: str


@dataclass
class Env:
    root: Path
    cdir: Path           # the draft campaign directory
    cfg: dict
    br: Callable[..., Any]
    now: float
    started_today: int = 0
    log: DecisionLog | None = None


def _one(x: Any) -> dict:
    return (x[0] if x else {}) if isinstance(x, list) else (x or {})


def gate_verdict(gate: dict) -> tuple[str, str]:
    """('approved'|'revise'|'open', text) from a gate's status and its latest comment / close reason."""
    if gate.get("status") != "closed":
        return "open", ""
    text = (gate.get("close_reason") or "").strip()
    if not text:
        comments = gate.get("comments") or []
        if comments:
            text = (comments[-1].get("text") or "").strip()
    low = text.lower()
    if low.startswith("approved"):
        return "approved", text
    return "revise", text or "closed without an approval reason"


def _ensure_gate(env: Env) -> dict:
    st = store.load_state(env.cdir)
    if st.get("gate_id"):
        return _one(env.br("show", st["gate_id"]))
    camp = store.load_campaign(env.cdir)
    lines = "\n".join(f"- {i['epic']} ({i.get('roadmap') or i.get('kind')}): {i['title']}" for i in camp["items"])
    labels = ["gate:campaign-next"] + [f"initiative:{s}" for s in initiatives(env.cfg)]
    g = _one(env.br("create", f"Approve campaign {camp['id']}", "--type", "gate", "--priority", "1",
                    "--assignee", env.cfg["continuation"]["gate_assignee"], "--labels", ",".join(labels),
                    "--description", f"## What's being approved\n\nCampaign {camp['id']} "
                                     f"(items hash {store.items_hash(camp['items'])}):\n\n{lines}\n\n"
                                     f"## How to answer\n\nClose with --reason \"approved: ...\" to start, "
                                     f"or \"revise: <what to change>\" to discard and re-pull."))
    st["gate_id"], st["gate_filed"] = g["id"], iso(env.now)
    store.save_state(env.cdir, st)
    if env.log:
        env.log.decision("gate_filed", f"filed {g['id']} for {camp['id']}", "continuation policy needs a human answer")
    return g


class Manual:
    name = "manual"

    def evaluate(self, env: Env) -> Decision:
        return Decision("wait", f"awaiting `campaign approve {env.cdir.name}`")


class Gate:
    name = "gate"

    def evaluate(self, env: Env) -> Decision:
        g = _ensure_gate(env)
        verdict, text = gate_verdict(_one(env.br("show", g["id"])))
        if verdict == "approved":
            return Decision("start", f"gate {g['id']}: {text}")
        if verdict == "revise":
            return Decision("reject", f"gate {g['id']}: {text}")
        return Decision("wait", f"gate {g['id']} is open")


class Timeout(Gate):
    name = "timeout"

    def evaluate(self, env: Env) -> Decision:
        d = super().evaluate(env)
        if d.action != "wait":
            return d
        st = store.load_state(env.cdir)
        filed = st.get("drafted")
        hours = float(env.cfg["continuation"]["timeout_h"])
        if filed and env.now - _ts(filed) >= hours * 3600:
            return Decision("start", f"no veto within {hours:g}h of drafting; auto-approved")
        return Decision("wait", d.reason + f"; auto-approves {hours:g}h after drafting unless vetoed")


class Auto:
    name = "auto"

    def evaluate(self, env: Env) -> Decision:
        cap = int(env.cfg["continuation"]["max_campaigns_per_day"])
        if env.started_today >= cap:
            return Decision("wait", f"already started {env.started_today} campaign(s) today (cap {cap})")
        return Decision("start", "auto policy")


def _ts(s: str) -> float:
    import calendar
    return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))


POLICIES = {p.name: p for p in (Manual(), Gate(), Timeout(), Auto())}


def get(name: str):
    if name not in POLICIES:
        raise SystemExit(f"unknown continuation policy {name!r}; choose from {sorted(POLICIES)}")
    return POLICIES[name]
