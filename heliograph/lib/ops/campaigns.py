from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

from campaign import guide, store as cstore

from . import STALE, Outcome, act

Run = Callable[[list], str]
log = logging.getLogger(__name__)


def item_hash(root: Path, ref: str, verb: str) -> str | None:
    """The 8-character hash a button carries for a campaign or a stopped item."""
    if verb in ("t", "R", "D", "W", "K"):
        sig = guide.park_sig(root, ref)
    elif (root / ref).is_dir() and (root / ref / "campaign.yaml").exists():
        sig = guide.camp_sig(root / ref, verb)
    else:
        sig = None
    return hashlib.sha256(f"{ref}|{verb}|{sig}".encode()).hexdigest()[:8] if sig else None


# the bot's hash letter for each campaign and stopped-item verb ("x": the bot has no Stop button)
LETTERS = {"campaign-approve": "A", "start": "S", "pause": "p", "resume": "u", "stop": "x",
           "retry": "R", "drop": "D", "answer": "W", "accept-defaults": "K"}


def campaign_hash(root: Path, cid: str, verb: str) -> str | None:
    """The hash on a campaign button that shows more than the bot's. Approving or starting also covers campaign.yaml
    itself: the bot's signature does not change when an item is added, and the owner must have seen what they approve.

    It also covers the control files themselves: the bot's only says paused or not, so a campaign that was resumed
    and paused again would still take the old Resume and lose the newer pause."""
    h = item_hash(root, cid, LETTERS[verb])
    if not h:
        return None
    seen = b""
    for name in ("PAUSE", "STOP", "RESUMED"):     # RESUMED is left by `campaign resume`
        f = root / cid / name
        try:
            seen += f"|{name}|{f.stat().st_mtime_ns}|".encode() + f.read_bytes()
        except FileNotFoundError:
            continue
    if verb in ("campaign-approve", "start"):
        seen += (root / cid / "campaign.yaml").read_bytes()
    return hashlib.sha256(h.encode() + seen).hexdigest()[:8] if seen else h


def park_hash(root: Path, ref: str, verb: str) -> str | None:
    """The hash on a stopped item's button. The bot's does not change when the item runs again and stops with the
    same words, so this also covers when it stopped and what was said then."""
    h = item_hash(root, ref, LETTERS[verb])
    if not h:
        return None
    rec = (guide.resolve_ref(root, ref) or ("", {}))[1]
    seen = json.dumps([h, rec.get("parked_at"), rec.get("summary"), rec.get("reason")], default=str)
    return hashlib.sha256(seen.encode()).hexdigest()[:8]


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


def wake(root: Path, run_campaign: Callable[[str], object], gid: str | None = None, ref: str | None = None) -> None:
    """Start the runner again for a campaign that gave up waiting on this gate or item (the tick does the same)."""
    for cid in cstore.list_ids(root) if root.is_dir() else []:
        try:
            st = cstore.load_state(root / cid)
            if st.get("status") != "halted" or not cstore.awaiting_human(st) or cstore.control(root / cid):
                continue
            if (gid and any(e.get("gate") == gid for e in st.get("awaited") or [])) or (ref and ref in st.get("items", {})):
                run_campaign(cid)
                return
        except Exception:  # noqa: BLE001 - the answer is recorded; the next tick can still restart it
            log.warning("could not restart campaign %s", cid)


def lab_root(root: Path, meta: Path) -> Path:
    """Lab repo: `lab_root` in a campaign budget (newest first), else $HELIOGRAPH_LAB_ROOT / sibling."""
    for cid in sorted(cstore.list_ids(root) if root.is_dir() else [], reverse=True):
        try:
            camp = cstore.load_campaign(root / cid)
        except Exception:  # noqa: BLE001
            continue
        for b in [camp.get("budget")] + [i.get("budget") for i in camp.get("items") or []]:
            if isinstance(b, dict) and b.get("lab_root"):
                return Path(str(b["lab_root"])).expanduser()
    from experiment.driver import resolve_lab_root
    return resolve_lab_root(None, meta)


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
