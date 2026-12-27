from __future__ import annotations

import hashlib
from typing import Any, Callable

from . import dry_run


def gate_hash(g: dict) -> str:
    s = "\n".join(str(g.get(k) or "") for k in ("id", "title", "description", "updated_at"))
    return hashlib.sha256(s.encode()).hexdigest()[:8]


def is_stale(g: dict | None, h: str) -> bool:
    return not g or g.get("status") != "open" or gate_hash(g) != h


def close(br: Callable[..., Any], gid: str, reason: str) -> None:
    if not dry_run():
        br("close", gid, "--reason", reason, json=False)


def comment(br: Callable[..., Any], iid: str, actor: str, message: str) -> None:
    if not dry_run():
        br("comments", "add", iid, "--actor", actor, "--message", message, json=False)
