from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

from campaign import guide

from . import STALE, Outcome, act

Run = Callable[[list], str]


def item_hash(root: Path, ref: str, verb: str) -> str | None:
    """The 8-character hash a button carries for a campaign or a stopped item."""
    if verb in ("t", "R", "D", "W", "K"):
        sig = guide.park_sig(root, ref)
    elif (root / ref).is_dir() and (root / ref / "campaign.yaml").exists():
        sig = guide.camp_sig(root / ref, verb)
    else:
        sig = None
    return hashlib.sha256(f"{ref}|{verb}|{sig}".encode()).hexdigest()[:8] if sig else None


def stale(root: Path, cid: str, verb: str, h: str | None) -> bool:
    """`h` None means the caller shows no version (CLI); a given hash must still match."""
    return h is not None and item_hash(root, cid, verb) != h


def approve(run: Run, cid: str, owner: str, root: Path | None = None, h: str | None = None) -> Outcome:
    if root and stale(root, cid, "A", h):
        return STALE
    return act(f"campaign approve {cid} --by {owner}", lambda: run(["campaign", "approve", cid, "--by", owner]), ("S",))


def resume(run: Run, cid: str, root: Path | None = None, h: str | None = None) -> Outcome:
    if root and stale(root, cid, "u", h):
        return STALE
    return act(f"campaign resume {cid}", lambda: run(["campaign", "resume", cid]), ("s", "p"))


def stop(run: Run, cid: str) -> Outcome:
    return act(f"campaign stop {cid}", lambda: run(["campaign", "stop", cid]))


def pause(cdir: Path, note: str) -> Outcome:
    return act(f"write {cdir / 'PAUSE'}", lambda: (cdir / "PAUSE").write_text(note), ("u",))


def launch(meta: Path, cdir: Path, cid: str) -> Outcome:
    """Start `campaign run <cid>` detached, logging to the campaign's run.log."""
    def spawn():
        env = {**os.environ, "HELIOGRAPH_META_REPO": str(meta),
               "PYTHONPATH": str(Path(__file__).resolve().parents[1]) + os.pathsep + os.environ.get("PYTHONPATH", "")}
        with open(cdir / "run.log", "a") as lf:
            subprocess.Popen([sys.executable, "-m", "campaign", "run", cid], cwd=meta, env=env, stdout=lf, stderr=lf,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    return act(f"start: campaign run {cid} (log {cdir / 'run.log'})", spawn, ("s", "p"))


start = launch
