from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from . import STALE, Outcome, act


def gate_hash(g: dict) -> str:
    s = "\n".join(str(g.get(k) or "") for k in ("id", "title", "description", "updated_at"))
    return hashlib.sha256(s.encode()).hexdigest()[:8]


def is_stale(g: dict | None, h: str) -> bool:
    return not g or g.get("status") != "open" or gate_hash(g) != h


def current(br: Callable[..., Any], gid: str) -> dict | None:
    res = br("show", gid)
    return res[0] if isinstance(res, list) and res else res or None


def close(br: Callable[..., Any], gid: str, reason: str) -> Outcome:
    return act(f"br close {gid} --reason {reason!r}", lambda: br("close", gid, "--reason", reason, json=False))


def comment(br: Callable[..., Any], iid: str, actor: str, message: str) -> Outcome:
    return act(f"br comments add {iid} --actor {actor} --message {message!r}",
               lambda: br("comments", "add", iid, "--actor", actor, "--message", message, json=False))


def check_merged(gh: Callable[[list], str], pr: str | int, repo: str | None = None) -> Outcome:
    """A read, so it also runs in dry run."""
    out = gh(["pr", "view", str(pr), "--json", "state"] + (["-R", repo] if repo else []))
    state = str((json.loads(out or "{}") or {}).get("state") or "unknown")
    return Outcome(state == "MERGED", f"PR #{pr} is {state.lower()}")


def approve(br: Callable[..., Any], gid: str, h: str, via: str, gh: Callable[[list], str] | None = None,
            pr: str | int | None = None, repo: str | None = None) -> Outcome:
    """Pass `gh` and `pr` for a gate:build-to-deploy gate: it is only approved once the PR is merged."""
    if is_stale(current(br, gid), h):
        return STALE
    if pr is not None:
        merged = check_merged(gh, pr, repo) if gh else Outcome(False, "cannot check the merge: no gh")
        if not merged.ok:
            return merged
    return close(br, gid, f"approved: via {via}")


def revise(br: Callable[..., Any], gid: str, h: str, text: str) -> Outcome:
    if is_stale(current(br, gid), h):
        return STALE
    return close(br, gid, f"revise: {text}")
