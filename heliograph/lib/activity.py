"""Is the owner working with Claude right now? (best effort, never raises)

Three signals, any one of which counts as "active" (see USAGE.md, "Owner activity"):

1. ``busy_until`` in the shared ledger: the owner said so (``python3 -m usage busy 2h``).
2. A local interactive Claude Code session (a ``claude`` process on a terminal, not ``-p``/``--print``)
   whose project transcript changed in the last ``local_idle_s`` seconds.
3. Foreign usage: the 5-hour utilization rose while none of our runs was live (claude.ai, the phone, another
   machine): the ledger records it as ``foreign.last_at``; it counts for ``hold_s`` seconds.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Callable


def _cwd(pid: str) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        pass
    try:  # macOS
        out = subprocess.run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], capture_output=True, text=True,
                             timeout=5).stdout
        return next((ln[1:] for ln in out.splitlines() if ln.startswith("n")), None)
    except (OSError, subprocess.SubprocessError):
        return None


def interactive_claude_cwds(ps: Callable[[], str] | None = None) -> list[str | None]:
    """cwd of each interactive `claude` process (one with a terminal, not run with -p/--print)."""
    try:
        text = ps() if ps else subprocess.run(["ps", "-eo", "pid=,tty=,args="], capture_output=True,
                                              text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid, tty, args = parts
        if tty in ("?", "??", "-"):
            continue
        toks = args.split()
        if not any(Path(t).name == "claude" for t in toks[:3]):
            continue
        if "-p" in toks or "--print" in toks:
            continue
        out.append(_cwd(pid))
    return out


def project_dir(cwd: str, home: Path) -> Path:
    """Where Claude Code keeps the transcripts of sessions started in `cwd`."""
    return home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)


def local_active(now: float, idle_s: float, home: Path | None = None,
                 ps: Callable[[], str] | None = None) -> str | None:
    """A short description of the first recently-active interactive session, or None."""
    home = home or Path.home()
    for cwd in interactive_claude_cwds(ps):
        if cwd is None:
            return "interactive claude session (cwd unknown)"
        d = project_dir(cwd, home)
        try:
            newest = max((p.stat().st_mtime for p in d.glob("*.jsonl")), default=None)
        except OSError:
            newest = None
        if newest is None or now - newest < idle_s:   # no transcript found: assume active (the safe side)
            return f"interactive claude session in {cwd}"
    return None


def owner_active(ledger_state: dict, now: float, cfg: dict,
                 local: Callable[[float, float], str | None] | None = None) -> str | None:
    """Why the owner counts as active now (busy flag, local session, foreign usage), or None."""
    busy = ledger_state.get("busy_until")
    if busy and busy > now:
        return "owner marked busy"
    foreign = (ledger_state.get("foreign") or {}).get("last_at")
    if foreign and now - foreign < float(cfg.get("hold_s", 1200)):
        return "usage rose while no campaign run was live"
    if cfg.get("detect_local", True):
        try:
            why = (local or local_active)(now, float(cfg.get("local_idle_s", 600)))
        except Exception:  # noqa: BLE001 - detection is best effort
            why = None
        if why:
            return why
    return None
