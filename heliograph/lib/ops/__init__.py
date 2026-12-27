"""Owner operations shared by the Telegram bridge and the dashboard. Imports nothing from channels or dashboard."""
from __future__ import annotations

import os

# Minor choice: one process-wide switch, also readable from the environment so child processes inherit it.
ENV = "HELIOGRAPH_DRY_RUN"


def set_dry_run(on: bool) -> None:
    if on:
        os.environ[ENV] = "1"
    else:
        os.environ.pop(ENV, None)


def dry_run() -> bool:
    return os.environ.get(ENV) == "1"
