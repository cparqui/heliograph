from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import dry_run

Run = Callable[[list], str]


def approve(run: Run, cid: str, owner: str) -> None:
    if not dry_run():
        run(["campaign", "approve", cid, "--by", owner])


def resume(run: Run, cid: str) -> None:
    if not dry_run():
        run(["campaign", "resume", cid])


def pause(cdir: Path, note: str) -> None:
    if not dry_run():
        (cdir / "PAUSE").write_text(note)


def launch(meta: Path, cdir: Path, cid: str) -> None:
    """Start `campaign run <cid>` detached, logging to the campaign's run.log."""
    if dry_run():
        return
    env = {**os.environ, "HELIOGRAPH_META_REPO": str(meta),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1]) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    with open(cdir / "run.log", "a") as lf:
        subprocess.Popen([sys.executable, "-m", "campaign", "run", cid], cwd=meta, env=env, stdout=lf, stderr=lf,
                         stdin=subprocess.DEVNULL, start_new_session=True)
