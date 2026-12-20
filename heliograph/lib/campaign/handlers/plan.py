"""`plan` stage handler: a stub until the 'plan stage' epic lands. It parks, so the epic behind it is blocked."""
from __future__ import annotations

from ..types import Ctx, Result


def run(epic_id: str, ctx: Ctx) -> Result:
    return Result("parked", "plan handler not installed", reason="plan handler not installed")
