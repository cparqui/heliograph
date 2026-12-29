"""Owner operations shared by the Telegram bridge and the dashboard. Imports nothing from channels or dashboard."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable

# Minor choice: one process-wide switch, also readable from the environment so child processes inherit it.
ENV = "HELIOGRAPH_DRY_RUN"


def set_dry_run(on: bool) -> None:
    if on:
        os.environ[ENV] = "1"
    else:
        os.environ.pop(ENV, None)


def dry_run() -> bool:
    return os.environ.get(ENV) == "1"


@dataclass
class Outcome:
    ok: bool
    message: str
    next_verbs: tuple = ()
    would: tuple = ()        # dry run only: the commands and file writes that were not made
    state: str = ""          # why a partial result: a PR state, "blocked", or the error of a failed follow-up
    warning: str = ""
    pr: str = ""             # the PR number behind a merge refusal


def act(what: str, fn: Callable[[], object], next_verbs: tuple = ()) -> Outcome:
    """Run one change, or in dry run only say what it would have been. Failures of `fn` propagate."""
    if dry_run():
        return Outcome(True, "dry run, nothing changed", next_verbs, (what,))
    fn()
    return Outcome(True, what, next_verbs)


STALE = Outcome(False, "this changed, here is the new version")
